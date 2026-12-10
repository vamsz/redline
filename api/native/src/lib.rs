//! Hot loops REDline's Python did one item at a time. Python keeps all logic and a pure-Python fallback for each.
//! - ULog reader (api/app/ulogfast.py): walk message headers, copy payloads.
//! - Shared CSV export (api/app/share.py): rows byte-identical to Python's f"{t:.9f}" / repr(v) text.
//! - MAVLink .tlog (api/app/parsers.py): clean files decoded with pymavlink's own message tables; anything pymavlink
//!   would have to repair (bad CRC, unknown id, signing, garbage) returns None and Python falls back to pymavlink.
//! - IRIG 106 Chapter 10 (api/app/ch10.py / icd.py): packet walk + MIL-STD-1553 F1 and ARINC 429 F0 decode, the
//!   same rules as ch10.ms1553 / ch10.arinc429; Python builds the channels and ICD values from the arrays.
//! - candump -l .log (api/app/parsers.py): lines parsed as python-can's reader does; anything it would read
//!   differently (or reject) returns None and python-can reads the file.
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

fn view<T: pyo3::buffer::Element>(b: &PyBuffer<T>) -> PyResult<&[T]> {
    if !b.is_c_contiguous() {
        return Err(PyValueError::new_err("buffer must be contiguous"));
    }
    // SAFETY: read-only view of a contiguous buffer that `b` keeps alive (and locked) for the borrow's lifetime.
    Ok(unsafe { std::slice::from_raw_parts(b.buf_ptr() as *const T, b.item_count()) })
}

fn le_bytes<'py>(py: Python<'py>, v: &[i64]) -> Bound<'py, PyBytes> {
    PyBytes::new_with(py, v.len() * 8, |out| {
        for (k, x) in v.iter().enumerate() {
            out[k * 8..k * 8 + 8].copy_from_slice(&x.to_le_bytes());
        }
        Ok(())
    })
    .expect("allocation")
}

/// Pure walk over ULog message headers (2-byte LE size, 1-byte type) from `start`.
/// Returns (offsets of 'D' data messages, offsets of all other messages, end); end > len(buf) = last message cut short.
fn walk(b: &[u8], start: usize) -> (Vec<i64>, Vec<i64>, usize) {
    let (mut data, mut other) = (Vec::with_capacity(b.len() / 48), Vec::new());
    let (n, mut i) = (b.len(), start);
    while i + 3 <= n {
        if b[i + 2] == b'D' {
            data.push(i as i64);
        } else {
            other.push(i as i64);
        }
        i += (b[i] as usize | (b[i + 1] as usize) << 8) + 3;
    }
    (data, other, i)
}

#[pyfunction]
fn ulog_walk<'py>(py: Python<'py>, buf: PyBuffer<u8>, start: usize) -> PyResult<(Bound<'py, PyBytes>, Bound<'py, PyBytes>, usize)> {
    let b = view(&buf)?;
    let (d, o, end) = py.allow_threads(|| walk(b, start));
    Ok((le_bytes(py, &d), le_bytes(py, &o), end))
}

/// Concatenate buf[o + skip : o + skip + size] for every offset o (one topic's payloads, in file order).
#[pyfunction]
fn gather<'py>(py: Python<'py>, buf: PyBuffer<u8>, offsets: PyBuffer<i64>, skip: usize, size: usize) -> PyResult<Bound<'py, PyBytes>> {
    let (b, offs) = (view(&buf)?, view(&offsets)?);
    if offs.iter().any(|&o| o < 0 || o as usize + skip + size > b.len()) {
        return Err(PyValueError::new_err("payload outside the buffer"));
    }
    PyBytes::new_with(py, offs.len() * size, |out| {
        for (k, &o) in offs.iter().enumerate() {
            let s = o as usize + skip;
            out[k * size..(k + 1) * size].copy_from_slice(&b[s..s + size]);
        }
        Ok(())
    })
}

/// Python's repr(float): shortest round-trip digits (Rust's `{:e}` gives the same digits), fixed notation when the
/// decimal exponent is in [-4, 16), else d.ddde+XX with at least two exponent digits. `tmp` is scratch space.
fn push_repr(x: f64, out: &mut Vec<u8>, tmp: &mut String) {
    use std::fmt::Write;
    if x.is_nan() {
        return out.extend_from_slice(b"nan");
    }
    if x.is_infinite() {
        return out.extend_from_slice(if x > 0.0 { b"inf" } else { b"-inf" });
    }
    tmp.clear();
    write!(tmp, "{x:e}").expect("fmt");
    let at = tmp.find('e').expect("{:e} has an exponent");
    let mut digits: Vec<u8> = tmp.as_bytes()[..at].iter().copied().filter(u8::is_ascii_digit).collect();
    let mut exp: i32 = tmp[at + 1..].parse().expect("integer exponent");
    let last = digits.len() - 1;
    if digits[last] % 2 == 1 {
        // Two n-digit strings may both read back as x (0.52921295166015625 -> ...562 / ...563). Rust's shortest mode
        // and Python both take the nearer one; only on an exact tie Rust takes the upper and Python the even one.
        // A tie is exactly n + 1 significant digits ending in 5 (a double's value is a finite decimal), and is checked
        // only when the even neighbour reads back as x at all (below a power of two it may not).
        digits[last] -= 1;
        let mut cand = String::with_capacity(32);
        if x < 0.0 {
            cand.push('-');
        }
        cand.push(digits[0] as char);
        if digits.len() > 1 {
            cand.push('.');
            cand.push_str(std::str::from_utf8(&digits[1..]).expect("digits"));
        }
        write!(cand, "e{exp}").expect("fmt");
        let tie = cand.parse::<f64>() == Ok(x) && {
            let exact = format!("{x:.59e}");
            let d: Vec<u8> = exact[..exact.find('e').expect("exponent")].bytes().filter(u8::is_ascii_digit).collect();
            d.len() > last + 1 && d[last + 1] == b'5' && d[last + 2..].iter().all(|&c| c == b'0')
        };
        if !tie {
            digits[last] += 1;
        }
    }
    while digits.len() > 1 && digits[digits.len() - 1] == b'0' {
        digits.pop();
    }
    if x.is_sign_negative() {
        out.push(b'-');
    }
    if (-4..16).contains(&exp) {
        if exp < 0 {
            out.extend_from_slice(b"0.");
            out.extend(std::iter::repeat(b'0').take((-exp - 1) as usize));
            out.extend_from_slice(&digits);
        } else {
            let k = exp as usize + 1;
            if digits.len() <= k {
                out.extend_from_slice(&digits);
                out.extend(std::iter::repeat(b'0').take(k - digits.len()));
                out.extend_from_slice(b".0");
            } else {
                out.extend_from_slice(&digits[..k]);
                out.push(b'.');
                out.extend_from_slice(&digits[k..]);
            }
        }
    } else {
        out.push(digits[0]);
        if digits.len() > 1 {
            out.push(b'.');
            out.extend_from_slice(&digits[1..]);
        }
        out.push(b'e');
        out.push(if exp < 0 { b'-' } else { b'+' });
        exp = exp.abs();
        if exp < 10 {
            out.push(b'0');
        }
        out.extend_from_slice(exp.to_string().as_bytes());
    }
}

/// A cell starting with '-' gets a leading ' (spreadsheet formula injection guard, = security.sanitize_csv_cell).
fn push_cell(cell: &[u8], out: &mut Vec<u8>) {
    if cell.first() == Some(&b'-') {
        out.push(b'\'');
    }
    out.extend_from_slice(cell);
}

/// CSV rows `t,<mid>,v\r\n`: t as f"{t:.9f}", v as repr(v), mid the already-escaped middle cells.
#[pyfunction]
fn csv_rows<'py>(py: Python<'py>, t: PyBuffer<f64>, v: PyBuffer<f64>, mid: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
    let (t, v) = (view(&t)?, view(&v)?);
    if t.len() != v.len() {
        return Err(PyValueError::new_err("t and v differ in length"));
    }
    let out = py.allow_threads(|| {
        use std::fmt::Write;
        let (mut out, mut cell) = (Vec::with_capacity(t.len() * (32 + mid.len())), Vec::with_capacity(32));
        let mut tmp = String::with_capacity(32);
        for (&a, &b) in t.iter().zip(v) {
            tmp.clear();
            write!(tmp, "{a:.9}").expect("fmt");
            push_cell(tmp.as_bytes(), &mut out);
            out.extend_from_slice(mid);
            cell.clear();
            push_repr(b, &mut cell, &mut tmp);
            push_cell(&cell, &mut out);
            out.extend_from_slice(b"\r\n");
        }
        out
    });
    Ok(PyBytes::new(py, &out))
}

fn x25(data: &[u8], crc_extra: u8) -> u16 {
    let mut crc: u16 = 0xFFFF;
    for &b in data.iter().chain(std::iter::once(&crc_extra)) {
        let mut tmp = b ^ (crc & 0xFF) as u8;
        tmp ^= tmp << 4;
        crc = (crc >> 8) ^ ((tmp as u16) << 8) ^ ((tmp as u16) << 3) ^ ((tmp as u16) >> 4);
    }
    crc
}

/// One message type as pymavlink decodes it: CRC extra, payload size, and its numeric scalar fields in pymavlink's
/// field order as (payload offset, struct code b/B/h/H/i/I/q/Q/f/d, channel number within the message).
type MsgDef = (u8, usize, Vec<(usize, u8, usize)>);
type Defs = std::collections::HashMap<u32, MsgDef>;

fn field(p: &[u8], off: usize, code: u8) -> f64 {
    let b = |n: usize| -> [u8; 8] {
        let mut a = [0u8; 8];
        a[..n].copy_from_slice(&p[off..off + n]);
        a
    };
    match code {
        b'b' => p[off] as i8 as f64,
        b'B' => p[off] as f64,
        b'h' => i16::from_le_bytes(b(2)[..2].try_into().unwrap()) as f64,
        b'H' => u16::from_le_bytes(b(2)[..2].try_into().unwrap()) as f64,
        b'i' => i32::from_le_bytes(b(4)[..4].try_into().unwrap()) as f64,
        b'I' => u32::from_le_bytes(b(4)[..4].try_into().unwrap()) as f64,
        b'q' => i64::from_le_bytes(b(8)) as f64,
        b'Q' => u64::from_le_bytes(b(8)) as f64,
        b'f' => f32::from_le_bytes(b(4)[..4].try_into().unwrap()) as f64,
        _ => f64::from_le_bytes(b(8)), // 'd'
    }
}

struct Chan {
    key: (u8, u32, usize), // system id, message id, channel number
    t: Vec<i64>,
    v: Vec<f64>,
}

/// Decode a clean tlog ([8-byte big-endian µs][MAVLink frame] ...), each frame with its own protocol's layout:
/// MAVLink 1 frames carry no extension fields (v1 defs), MAVLink 2 frames do (v2 defs; trimmed zeros restored).
/// Channels in first-seen order. None = not clean: Python uses pymavlink, which can resync garbage.
fn tlog(b: &[u8], v1: &Defs, v2: &Defs) -> Option<Vec<Chan>> {
    let (mut chans, mut index) = (Vec::<Chan>::new(), std::collections::HashMap::<(u8, u32, usize), usize>::new());
    let (mut pos, mut payload) = (0usize, Vec::new());
    while pos + 8 < b.len() {
        let tusec = u64::from_be_bytes(b[pos..pos + 8].try_into().unwrap());
        let f = &b[pos + 8..];
        let (hdr, sys, msgid, plen, total, defs) = match f[0] {
            0xFE => {
                if f.len() < 6 {
                    break; // truncated last record: pymavlink stops there too
                }
                (6usize, f[3], f[5] as u32, f[1] as usize, f[1] as usize + 8, v1)
            }
            0xFD => {
                if f.len() < 10 {
                    break;
                }
                if f[2] & !1 != 0 {
                    return None; // unknown incompat flags
                }
                // signed (flag 1): 13-byte signature after the CRC; pymavlink without a key reads it unchecked
                let sig = if f[2] & 1 != 0 { 13 } else { 0 };
                (10, f[5], u32::from_le_bytes([f[7], f[8], f[9], 0]), f[1] as usize, f[1] as usize + 12 + sig, v2)
            }
            _ => return None,
        };
        if f.len() < total {
            break;
        }
        let (crc_extra, size, fields) = defs.get(&msgid)?;
        if x25(&f[1..hdr + plen], *crc_extra) != u16::from_le_bytes([f[hdr + plen], f[hdr + plen + 1]]) {
            return None;
        }
        payload.clear();
        payload.extend_from_slice(&f[hdr..hdr + plen.min(*size)]);
        payload.resize(*size, 0); // pymavlink zero-pads short (MAVLink 2 trimmed) payloads, cuts long ones
        let t_ns = ((tusec as f64) * 1.0e-6 * 1e9).round_ties_even() as i64; // = round(tusec * 1e-6 * 1e9)
        for &(off, code, fid) in fields {
            let k = *index.entry((sys, msgid, fid)).or_insert_with(|| {
                chans.push(Chan { key: (sys, msgid, fid), t: Vec::new(), v: Vec::new() });
                chans.len() - 1
            });
            chans[k].t.push(t_ns);
            chans[k].v.push(field(&payload, off, code));
        }
        pos += 8 + total;
    }
    Some(chans)
}

fn f64_bytes<'py>(py: Python<'py>, v: &[f64]) -> Bound<'py, PyBytes> {
    PyBytes::new_with(py, v.len() * 8, |out| {
        for (k, x) in v.iter().enumerate() {
            out[k * 8..k * 8 + 8].copy_from_slice(&x.to_le_bytes());
        }
        Ok(())
    })
    .expect("allocation")
}

type TlogOut<'py> = Vec<(u8, u32, usize, Bound<'py, PyBytes>, Bound<'py, PyBytes>)>;

#[pyfunction]
fn tlog_decode<'py>(py: Python<'py>, buf: PyBuffer<u8>, v1: Defs, v2: Defs) -> PyResult<Option<TlogOut<'py>>> {
    let b = view(&buf)?;
    let Some(chans) = py.allow_threads(|| tlog(b, &v1, &v2)) else { return Ok(None) };
    Ok(Some(chans.iter().map(|c| (c.key.0, c.key.1, c.key.2, le_bytes(py, &c.t), f64_bytes(py, &c.v))).collect()))
}

fn hexval(c: u8) -> Option<u8> {
    (c as char).to_digit(16).map(|d| d as u8)
}

struct Frames {
    t: Vec<f64>,
    id: Vec<i64>,
    ext: Vec<u8>,
    data: Vec<u8>,
    end: Vec<i64>,
}

/// python-can's CanutilsLogReader, for the lines it reads unambiguously: "(ts) chan id#data [R|T]".
/// Error frames (CAN_ERR_FLAG + bus error) and remote frames are left out: REDline's decoder skips them.
fn candump(b: &[u8]) -> Option<Frames> {
    let mut f = Frames { t: Vec::new(), id: Vec::new(), ext: Vec::new(), data: Vec::new(), end: Vec::new() };
    if b.iter().any(|&c| (c < 0x20 && !matches!(c, b'\t' | b'\n' | b'\r' | b' ')) || c >= 0x80) {
        return None; // other whitespace / non-ASCII: Python's str.split rules differ
    }
    for line in b.split(|&c| c == b'\n') {
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if line.contains(&b'\r') {
            return None; // a lone CR is a line break for Python's text reader
        }
        let s = std::str::from_utf8(line).ok()?.trim_matches(|c: char| c.is_ascii_whitespace());
        if s.is_empty() {
            continue;
        }
        let tok: Vec<&str> = s.split_ascii_whitespace().collect();
        let sb = s.as_bytes();
        let rx_col = sb.len() >= 2 && sb[sb.len() - 2] == b' ' && matches!(sb[sb.len() - 1], b'r' | b'R' | b't' | b'T');
        if tok.len() != if rx_col { 4 } else { 3 } {
            return None;
        }
        let ts = tok[0].strip_prefix('(')?.strip_suffix(')')?;
        if !ts.bytes().all(|c| c.is_ascii_digit() || c == b'.') || ts.is_empty() {
            return None; // Python's float() also takes exponents, "inf", "_": leave those to it
        }
        let t: f64 = ts.parse().ok()?;
        let (id_s, data) = tok[2].split_once('#')?;
        if id_s.is_empty() || !id_s.bytes().all(|c| c.is_ascii_hexdigit()) {
            return None;
        }
        let can_id = u64::from_str_radix(id_s, 16).ok()?;
        let mut data = data.as_bytes();
        if data.first() == Some(&b'#') {
            if !data.get(1)?.is_ascii_digit() {
                return None; // FD flags: python-can reads int(data[1])
            }
            data = &data[2..];
        }
        if matches!(data.first(), Some(b'r' | b'R')) {
            if data.len() > 1 && !data[1..].iter().all(u8::is_ascii_digit) {
                return None;
            }
            continue; // remote frame
        }
        if (can_id & 0x2000_0000) != 0 && (can_id & 0x80) != 0 {
            continue; // error frame
        }
        for pair in data.chunks(2) {
            let mut v = 0u8;
            for &c in pair {
                v = v * 16 + hexval(c)?; // an odd last digit is one byte, as int("C", 16)
            }
            f.data.push(v);
        }
        f.t.push(t);
        f.id.push((can_id & 0x1FFF_FFFF) as i64);
        f.ext.push((id_s.len() > 3) as u8);
        f.end.push(f.data.len() as i64);
    }
    Some(f)
}

type CandumpOut<'py> = (Bound<'py, PyBytes>, Bound<'py, PyBytes>, Bound<'py, PyBytes>, Bound<'py, PyBytes>,
                        Bound<'py, PyBytes>);

#[pyfunction]
fn candump_frames<'py>(py: Python<'py>, buf: PyBuffer<u8>) -> PyResult<Option<CandumpOut<'py>>> {
    let b = view(&buf)?;
    let Some(f) = py.allow_threads(|| candump(b)) else { return Ok(None) };
    Ok(Some((f64_bytes(py, &f.t), le_bytes(py, &f.id), PyBytes::new(py, &f.ext), PyBytes::new(py, &f.data),
             le_bytes(py, &f.end))))
}

#[derive(Default)]
struct Ch10 {
    first_rtc: Option<i64>,
    // 1553 messages kept by the decoder (no bus error, at least one data word)
    m_seq: Vec<i64>,
    m_rtc: Vec<i64>,
    m_key: Vec<i64>, // rt << 6 | tr << 5 | sa
    m_end: Vec<i64>, // end offset of this message's data words in `words`
    words: Vec<u16>,
    // 429 words kept by the decoder (no parity error)
    a_seq: Vec<i64>,
    a_rtc: Vec<i64>,
    a_lab: Vec<i64>, // label << 2 | sdi
    a_data: Vec<i64>,
    a_ssm: Vec<u8>,
}

fn u16le(b: &[u8], i: usize) -> u16 {
    u16::from_le_bytes([b[i], b[i + 1]])
}

/// ch10.packets + ms1553 + arinc429 (see their docstrings for the field layouts), keeping what icd.decode keeps.
fn ch10_walk(b: &[u8]) -> Ch10 {
    let (mut c, mut pos, mut seq) = (Ch10::default(), 0usize, 0i64);
    while pos + 24 <= b.len() {
        let h = &b[pos..pos + 24];
        let plen = u32::from_le_bytes(h[4..8].try_into().unwrap()) as usize;
        let dlen = u32::from_le_bytes(h[8..12].try_into().unwrap()) as usize;
        if u16le(h, 0) != 0xEB25 || plen < 24 || dlen > plen || pos + plen > b.len() {
            break; // broken header or cut short: ch10.packets stops here too
        }
        let (flags, dt) = (h[14], h[15]);
        let mut r = [0u8; 8];
        r[..6].copy_from_slice(&h[16..22]);
        let prtc = i64::from_le_bytes(r);
        let rest = &b[pos + 24..pos + plen];
        let sec = if flags & 0x80 != 0 { 12 } else { 0 };
        let body = &rest[sec.min(rest.len())..(sec + dlen).min(rest.len())];
        c.first_rtc.get_or_insert(prtc);
        if dt == 0x19 {
            let mut w4 = [0u8; 4];
            w4[..body.len().min(4)].copy_from_slice(&body[..body.len().min(4)]);
            let count = u32::from_le_bytes(w4) & 0xFF_FFFF;
            let mut p = 4usize;
            for _ in 0..count {
                if p + 14 > body.len() {
                    break;
                }
                let mut r = [0u8; 8];
                r[..6].copy_from_slice(&body[p..p + 6]);
                let ipts = i64::from_le_bytes(r);
                let (bsw, length) = (u16le(body, p + 8), u16le(body, p + 12) as usize);
                p += 14;
                let raw = &body[p.min(body.len())..(p + length).min(body.len())];
                p += length + (length & 1);
                let n = raw.len() / 2;
                if n < 1 {
                    continue;
                }
                let w: Vec<u16> = (0..n).map(|i| u16le(raw, 2 * i)).collect();
                let (rt2rt, err) = (bsw & 0x0800 != 0, bsw & (0x1000 | 0x0400 | 0x0200) != 0);
                let cw = w[0];
                let (rt, tx, sa) = ((cw >> 11) as i64, cw & 0x0400 != 0, ((cw >> 5) & 0x1F) as i64);
                let wc = if cw & 0x1F == 0 { 32 } else { (cw & 0x1F) as usize };
                let first = if sa == 0 || sa == 31 { n } else if rt2rt { 3 } else if tx { 2 } else { 1 };
                let data = &w[first.min(n)..(first + wc).min(n)];
                seq += 1;
                if err || data.is_empty() {
                    continue; // icd.decode: bus errors and messages without data words are dropped
                }
                c.m_seq.push(seq);
                c.m_rtc.push(if ipts != 0 { ipts } else { prtc });
                c.m_key.push(rt << 6 | (tx as i64) << 5 | sa);
                c.words.extend_from_slice(data);
                c.m_end.push(c.words.len() as i64);
            }
        } else if dt == 0x38 {
            let mut w4 = [0u8; 4];
            w4[..body.len().min(4)].copy_from_slice(&body[..body.len().min(4)]);
            let count = u32::from_le_bytes(w4) & 0xFFFF;
            let (mut p, mut rtc) = (4usize, prtc);
            for _ in 0..count {
                if p + 8 > body.len() {
                    break;
                }
                let ipdh = u32::from_le_bytes(body[p..p + 4].try_into().unwrap());
                let word = u32::from_le_bytes(body[p + 4..p + 8].try_into().unwrap());
                p += 8;
                rtc += (ipdh & 0xF_FFFF) as i64; // gap time in RTC ticks
                seq += 1;
                if ipdh & (1 << 22) != 0 {
                    continue; // parity error
                }
                let label = ((word & 0xFF) as u8).reverse_bits() as i64; // sent MSB first
                c.a_seq.push(seq);
                c.a_rtc.push(rtc);
                c.a_lab.push(label << 2 | ((word >> 8) & 0x3) as i64);
                c.a_data.push(((word >> 10) & 0x7_FFFF) as i64);
                c.a_ssm.push(((word >> 29) & 0x3) as u8);
            }
        }
        pos += plen;
    }
    c
}

#[pyfunction]
fn ch10_events<'py>(py: Python<'py>, buf: PyBuffer<u8>) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
    let b = view(&buf)?;
    let c = py.allow_threads(|| ch10_walk(b));
    let d = pyo3::types::PyDict::new(py);
    d.set_item("first_rtc", c.first_rtc)?;
    for (k, v) in [("m_seq", &c.m_seq), ("m_rtc", &c.m_rtc), ("m_key", &c.m_key), ("m_end", &c.m_end),
                   ("a_seq", &c.a_seq), ("a_rtc", &c.a_rtc), ("a_lab", &c.a_lab), ("a_data", &c.a_data)] {
        d.set_item(k, le_bytes(py, v))?;
    }
    let words: Vec<u8> = c.words.iter().flat_map(|w| w.to_le_bytes()).collect();
    d.set_item("words", PyBytes::new(py, &words))?;
    d.set_item("a_ssm", PyBytes::new(py, &c.a_ssm))?;
    Ok(d)
}

#[pymodule]
fn redline_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ch10_events, m)?)?;
    m.add_function(wrap_pyfunction!(candump_frames, m)?)?;
    m.add_function(wrap_pyfunction!(tlog_decode, m)?)?;
    m.add_function(wrap_pyfunction!(ulog_walk, m)?)?;
    m.add_function(wrap_pyfunction!(gather, m)?)?;
    m.add_function(wrap_pyfunction!(csv_rows, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::walk;

    /// Real flight (testdata/real, Pixhawk 6X hexa): message counts after the definitions section.
    #[test]
    fn walks_a_real_px4_log() {
        let b = std::fs::read("../../testdata/real/px4_v6x_hexa_flight.ulg").unwrap();
        let (d, o, end) = walk(&b, 113_224);
        assert_eq!((d.len(), o.len(), end), (67_470, 166 + 8 + 187 + 224, b.len()));
        assert!(d.windows(2).all(|w| w[0] < w[1]));
    }
}
