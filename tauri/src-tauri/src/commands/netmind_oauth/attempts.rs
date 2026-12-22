//! A callback belongs to its opening webview, even if an older IPC poll races it.
use std::collections::HashMap;

#[derive(Default)]
pub struct Attempts(HashMap<String, Option<String>>);

impl Attempts {
    pub fn open(&mut self, id: &str) -> Result<(), String> {
        if id.len() != 36 || !id.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-') {
            return Err("invalid OAuth attempt".into());
        }
        if self.0.contains_key(id) {
            return Err("duplicate OAuth attempt".into());
        }
        self.0.insert(id.into(), None);
        Ok(())
    }

    pub fn deliver(&mut self, id: &str, payload: String) {
        if let Some(slot @ None) = self.0.get_mut(id) {
            *slot = Some(payload);
        }
    }

    pub fn take(&mut self, id: &str) -> Option<String> {
        let result = self.0.get_mut(id)?.take()?;
        self.0.remove(id);
        Some(result)
    }

    pub fn cancel(&mut self, id: &str) {
        self.0.remove(id);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stale_poll_and_delivery_cannot_consume_or_overwrite_a_new_result() {
        let mut slots = Attempts::default();
        let old = "00000000-0000-0000-0000-000000000001";
        let new = "00000000-0000-0000-0000-000000000002";
        slots.open(old).unwrap();
        slots.open(new).unwrap();
        assert_eq!(slots.take(new), None);
        slots.deliver(new, "current".into());
        slots.cancel(old);
        slots.deliver(old, "late".into());
        slots.deliver(new, "duplicate".into());
        assert_eq!(slots.take(old), None);
        assert_eq!(slots.take(new).as_deref(), Some("current"));
        assert_eq!(slots.take(new), None);
    }
}
