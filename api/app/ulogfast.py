"""PX4 ULog data section without pyulog's per-message Python loop (13.5 s -> ~2.5 s on a real 300 MB flight).

pyulog still reads the definitions, info, parameters and logged messages and builds the same `Data` objects; only
the data messages are gathered here: one tight walk records where each message starts, then each topic's payloads
are joined in one go. Anything pyulog would repair or skip (appended data, corruption, unknown message types,
data before its subscription, odd sizes, a re-used message id) falls back to plain pyulog, so output never differs.
The walk and the joins run in Rust (api/native, `redline_native`) when the module is present, else in Python.
"""
import mmap
import struct
from array import array

import numpy as np
from pyulog import ULog

try:
    import redline_native as _rs  # api/native: built into the release image
except ImportError:  # dev checkout without the Rust module: same results, slower
    _rs = None


class _Unusual(Exception):
    pass


def read(path: str, names: list[str] | None = None) -> ULog:
    try:
        return _FastULog(path, names)
    except _Unusual:
        return ULog(path, names)


class _FastULog(ULog):
    def _read_file_data(self, message_name_filter_list, read_until=None):
        if read_until is not None or self._appended_offsets:
            raise _Unusual
        # Mapped, not read: the pages are file cache the OS can drop under pressure (a 16 GB laptop runs the whole
        # stack), and offsets live in 8-byte arrays, not Python ints.
        f = self._file_handle
        pos = f.tell()  # before mmap: on Windows creating the map moves the file position
        try:
            buf = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except (OSError, ValueError) as e:  # not a real file (BytesIO), or empty
            raise _Unusual from e
        try:
            return self._walk(buf, pos, message_name_filter_list)
        finally:
            f.seek(0, 2)  # where read() left it
            try:
                buf.close()
            except BufferError:  # a numpy view still alive (exception path): the GC unmaps it
                pass

    def _walk(self, buf, i, message_name_filter_list):
        n, data, other = len(buf), array("q"), array("q")
        if _rs:
            d, o, i = _rs.ulog_walk(buf, i)
            data.frombytes(d)
            other.frombytes(o)
        else:
            d_add, o_add = data.append, other.append
            while i + 3 <= n:  # the hot loop: header only
                if buf[i + 2] == 68:  # 'D'
                    d_add(i)
                else:
                    o_add(i)
                i += (buf[i] | buf[i + 1] << 8) + 3
        if i > n:  # last message cut short (log ended mid-write): pyulog drops it too
            (data if data and (not other or data[-1] > other[-1]) else other).pop()

        header, added_at, timed = self._MessageHeader(), {}, []
        for o in other:  # pass 1: everything but parameter changes / dropouts (those need the time so far)
            header.initialize(buf[o:o + 3])
            body, t = buf[o + 3:o + 3 + header.msg_size], header.msg_type
            try:
                if t == self.MSG_TYPE_INFO:
                    m = self._MessageInfo(body, header)
                    self._msg_info_dict[m.key] = m.value
                    self._msg_info_dict_types[m.key] = m.type
                elif t == self.MSG_TYPE_INFO_MULTIPLE:
                    self._add_message_info_multiple(self._MessageInfo(body, header, is_info_multiple=True))
                elif t == self.MSG_TYPE_PARAMETER_DEFAULT:
                    self._add_parameter_default(self._MessageParameterDefault(body, header))
                elif t == self.MSG_TYPE_ADD_LOGGED_MSG:
                    m = self._MessageAddLogged(body, header, self._message_formats)
                    if m.msg_id in added_at:
                        raise _Unusual
                    added_at[m.msg_id] = o
                    if message_name_filter_list is None or m.message_name in message_name_filter_list:
                        self._subscriptions[m.msg_id] = m
                    else:
                        self._filtered_message_ids.add(m.msg_id)
                elif t == self.MSG_TYPE_LOGGING:
                    self._logged_messages.append(self.MessageLogging(body, header))
                elif t == self.MSG_TYPE_LOGGING_TAGGED:
                    m = self.MessageLoggingTagged(body, header)
                    self._logged_messages_tagged.setdefault(m.tag, []).append(m)
                elif t in (self.MSG_TYPE_PARAMETER, self.MSG_TYPE_DROPOUT):
                    timed.append(o)
                elif t == self.MSG_TYPE_SYNC:
                    self._sync_seq_cnt += 1
                else:
                    raise _Unusual
            except (IndexError, KeyError, ValueError, OverflowError, struct.error) as e:
                raise _Unusual from e

        b = np.frombuffer(buf, np.uint8)
        offs = np.frombuffer(data, np.int64)
        mid = b[offs + 3].astype(np.uint16) | b[offs + 4].astype(np.uint16) << 8
        size = (b[offs].astype(np.int32) | b[offs + 1].astype(np.int32) << 8) - 2
        order = np.argsort(mid, kind="stable")
        bounds = np.flatnonzero(np.diff(mid[order])) + 1
        t_offs, t_vals = [np.zeros(0, np.int64)], [np.zeros(0, np.int64)]
        for g in np.split(order, bounds) if len(order) else []:
            m = int(mid[g[0]])
            sub = self._subscriptions.get(m)
            if sub is None:
                if m in self._filtered_message_ids and offs[g[0]] > added_at[m]:
                    continue
                raise _Unusual
            go, isz = offs[g], sub.dtype.itemsize
            if go[0] < added_at[m] or (size[g] < isz).any() or (size[g] > sub.max_data_size).any():
                raise _Unusual
            sub.buffer = (_rs.gather(buf, go, 5, isz) if _rs  # bytes copies: buf may close
                          else b"".join([buf[o + 5:o + 5 + isz] for o in go.tolist()]))
            if "timestamp" not in sub.dtype.names:
                raise _Unusual
            t_offs.append(go)
            t_vals.append(np.frombuffer(sub.buffer, sub.dtype)["timestamp"].astype(np.int64))

        to, tv = np.concatenate(t_offs), np.concatenate(t_vals)
        s = np.argsort(to, kind="stable")
        to, last = to[s], np.maximum.accumulate(np.maximum(tv[s], self._start_timestamp)) if len(s) else tv
        self._last_timestamp = int(last[-1]) if len(last) else self._start_timestamp
        del b, offs, mid, size, order
        for o in timed:  # pass 2: in file order, with the newest data timestamp before each one
            k = np.searchsorted(to, o)
            ts = int(last[k - 1]) if k else self._start_timestamp
            header.initialize(buf[o:o + 3])
            body = buf[o + 3:o + 3 + header.msg_size]
            try:
                if header.msg_type == self.MSG_TYPE_PARAMETER:
                    m = self._MessageInfo(body, header)
                    self._changed_parameters.append((ts, m.key, m.value))
                else:
                    self._dropouts.append(self.MessageDropout(body, header, ts))
            except (IndexError, KeyError, ValueError, OverflowError, struct.error) as e:
                raise _Unusual from e
