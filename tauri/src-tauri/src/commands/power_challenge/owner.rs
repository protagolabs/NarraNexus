//! Ordered menu ownership. Retain the high-water mark even after cancellation.
#[derive(Default)]
pub struct Owner {
    generation: u64,
    pub attempt: Option<String>,
}

impl Owner {
    pub fn update(&mut self, generation: u64, attempt: String, enabled: bool) -> bool {
        if generation < self.generation {
            return false;
        }
        if generation == self.generation && (enabled || self.attempt.as_ref() != Some(&attempt)) {
            return false;
        }
        self.generation = generation;
        self.attempt = enabled.then_some(attempt);
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn delayed_install_cannot_reclaim_the_menu() {
        let mut slot = Owner::default();
        assert!(slot.update(2, "new".into(), true));
        assert!(!slot.update(1, "old".into(), true));
        assert_eq!(slot.attempt.as_deref(), Some("new"));
        assert!(slot.update(2, "new".into(), false));
        assert!(!slot.update(2, "new".into(), true));
        assert_eq!(slot.attempt, None);
    }

    #[test]
    fn delayed_removal_cannot_disable_a_retry() {
        let mut slot = Owner::default();
        assert!(slot.update(1, "old".into(), true));
        assert!(slot.update(2, "new".into(), true));
        assert!(!slot.update(1, "old".into(), false));
        assert!(!slot.update(2, "old".into(), false));
        assert_eq!(slot.attempt.as_deref(), Some("new"));
    }
}
