//! 格式嗅探辅助：只解出压缩流开头若干字节（gzip/bzip2），用于判断是否是 tar 流。
//! xz（kind=2）不在本内核无界解码，明确拒绝并由 Python 侧有界解码器探测。

use std::fs::File;
use std::io::{self, Read};
use std::path::Path;
use std::slice;

use crate::error::*;
use crate::util::bytes_to_path;

const MAX_STREAM_HEAD_CAP: usize = 64 * 1024 * 1024;
const MAX_PATH_LEN: usize = 16 * 1024 * 1024;

fn read_head<R: Read>(mut reader: R, cap: usize) -> io::Result<Vec<u8>> {
    let mut out = Vec::with_capacity(cap);
    let mut buf = [0u8; 4096];
    while out.len() < cap {
        let want = (cap - out.len()).min(buf.len());
        let n = reader.read(&mut buf[..want])?;
        if n == 0 {
            break;
        }
        out.extend_from_slice(&buf[..n]);
    }
    Ok(out)
}

pub fn stream_head(path: &Path, kind: i32, cap: usize) -> Result<Vec<u8>, Failure> {
    if kind == 2 {
        return Err(Failure::new(
            CODE_UNSUPPORTED,
            "xz 流探测已停用，请由 Python 侧有界解码器处理",
        ));
    }
    if cap > MAX_STREAM_HEAD_CAP {
        return Err(Failure::new(CODE_DATA, "流头部输出上限过大"));
    }
    if cap == 0 {
        return Ok(Vec::new());
    }
    let file = File::open(path).map_err(|err| Failure::new(CODE_IO, format!("打开文件失败: {err}")))?;
    match kind {
        0 => {
            let decoder = flate2::read::GzDecoder::new(file);
            read_head(decoder, cap).map_err(|err| Failure::new(CODE_DATA, format!("读取 gzip 流失败: {err}")))
        }
        1 => {
            let decoder = bzip2_rs::DecoderReader::new(file);
            read_head(decoder, cap).map_err(|err| Failure::new(CODE_DATA, format!("读取 bzip2 流失败: {err}")))
        }
        other => Err(Failure::new(CODE_DATA, format!("未知的流类型: {other}"))),
    }
}

unsafe fn write_error(buf: *mut u8, capacity: usize, message: &str) {
    if buf.is_null() || capacity == 0 {
        return;
    }
    let bytes = message.as_bytes();
    let length = bytes.len().min(capacity.saturating_sub(1));
    std::ptr::copy_nonoverlapping(bytes.as_ptr(), buf, length);
    *buf.add(length) = 0;
}

#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn yuzip_stream_head(
    path_ptr: *const u8,
    path_len: usize,
    kind: i32,
    out_ptr: *mut u8,
    out_cap: usize,
    out_len_ptr: *mut usize,
    error_buf: *mut u8,
    error_cap: usize,
) -> i32 {
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        if path_ptr.is_null() || path_len == 0 {
            return Err(Failure::new(CODE_IO, "路径为空"));
        }
        if out_ptr.is_null() && out_cap > 0 {
            return Err(Failure::new(CODE_IO, "输出缓冲为空"));
        }
        if out_cap > MAX_STREAM_HEAD_CAP || path_len > MAX_PATH_LEN {
            return Err(Failure::new(CODE_IO, "流探测参数规模超出上限"));
        }
        let path = bytes_to_path(slice::from_raw_parts(path_ptr, path_len))?;
        let head = stream_head(&path, kind, out_cap)?;
        if !out_ptr.is_null() && !head.is_empty() {
            std::ptr::copy_nonoverlapping(head.as_ptr(), out_ptr, head.len());
        }
        if !out_len_ptr.is_null() {
            *out_len_ptr = head.len();
        }
        Ok(())
    }));
    match result {
        Ok(Ok(())) => 0,
        Ok(Err(failure)) => {
            write_error(error_buf, error_cap, &failure.message);
            failure.code
        }
        Err(_) => {
            write_error(error_buf, error_cap, "原生流探测内核内部异常");
            CODE_INTERNAL
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn xz_stream_head_rejected_before_opening_path() {
        // 使用不存在的路径：若在 File::open 之后才拒绝，错误码会是 CODE_IO 而非 CODE_UNSUPPORTED。
        let path = std::env::temp_dir().join(format!(
            "yuzip-probe-missing-xz-{}-nonexistent.xz",
            std::process::id()
        ));
        assert!(!path.exists());
        let err = stream_head(&path, 2, 512).unwrap_err();
        assert_eq!(err.code, CODE_UNSUPPORTED);
        assert!(err.message.contains("有界解码器"), "{}", err.message);
    }

    #[test]
    fn gzip_stream_head_still_works() {
        use std::io::Write;
        let mut gz = Vec::new();
        {
            let mut enc = flate2::write::GzEncoder::new(&mut gz, flate2::Compression::default());
            enc.write_all(b"ustar payload header probe").unwrap();
            enc.finish().unwrap();
        }
        let path = std::env::temp_dir().join(format!(
            "yuzip-probe-gzip-{}-test.gz",
            std::process::id()
        ));
        std::fs::write(&path, &gz).unwrap();
        let head = stream_head(&path, 0, 16).unwrap();
        let _ = std::fs::remove_file(&path);
        assert_eq!(head, b"ustar payload he");
    }
}
