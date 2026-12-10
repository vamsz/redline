//! Hot loops of the PX4 ULog reader (api/app/ulogfast.py). Python keeps all format logic (definitions, parameters,
//! fallbacks to pyulog); Rust only walks message headers and copies payloads, which Python did one message at a time.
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

#[pymodule]
fn redline_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ulog_walk, m)?)?;
    m.add_function(wrap_pyfunction!(gather, m)?)?;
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
