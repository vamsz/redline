//! Hot loops REDline's Python did one item at a time. Python keeps all logic and a pure-Python fallback for each.
//! - ULog reader (api/app/ulogfast.py): walk message headers, copy payloads.
//! - Shared CSV export (api/app/share.py): rows byte-identical to Python's f"{t:.9f}" / repr(v) text.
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

#[pymodule]
fn redline_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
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
