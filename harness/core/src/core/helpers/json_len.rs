//! The size of a value serialized as JSON, counted without building the JSON.
use serde::Serialize;

/// The length in bytes of `value` serialized as compact JSON.
pub(crate) fn json_len<T: Serialize + ?Sized>(value: &T) -> serde_json::Result<usize> {
    let mut counter = ByteCounter(0);
    serde_json::to_writer(&mut counter, value)?;
    Ok(counter.0)
}

struct ByteCounter(usize);

impl std::io::Write for ByteCounter {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0 = self.0.saturating_add(bytes.len());
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::json_len;

    #[test]
    fn counts_the_bytes_serde_json_writes() {
        let value = json!({ "text": "héllo \"quoted\"", "items": [1, 2.5, null, true] });
        assert_eq!(
            json_len(&value).unwrap(),
            serde_json::to_vec(&value).unwrap().len()
        );
    }
}
