//! Ordered menu ownership. Retain the high-water mark even after cancellation.
#[derive(Default)]
pub struct Owner {
    allocated: u64,
    generation: u64,
    pub attempt: Option<String>,
}

impl Owner {
    pub fn reserve(&mut self) -> u64 {
        self.allocated += 1;
        self.allocated
    }

    pub fn update(&mut self, generation: u64, attempt: String, enabled: bool) -> bool {
        if generation == 0
            || generation > self.allocated
            || generation < self.generation
            || (enabled && generation != self.allocated)
        {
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
        assert_eq!(slot.reserve(), 1);
        assert_eq!(slot.reserve(), 2);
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
        assert_eq!(slot.reserve(), 1);
        assert!(slot.update(1, "old".into(), true));
        assert_eq!(slot.reserve(), 2);
        assert!(slot.update(2, "new".into(), true));
        assert!(!slot.update(1, "old".into(), false));
        assert!(!slot.update(2, "old".into(), false));
        assert_eq!(slot.attempt.as_deref(), Some("new"));
    }

    #[test]
    fn reservation_survives_a_webview_reload() {
        let mut slot = Owner::default();
        let old = slot.reserve();
        assert!(slot.update(old, "old".into(), true));
        assert!(slot.update(old, "old".into(), false));
        let pending = slot.reserve();
        let reloaded = slot.reserve();
        assert!(!slot.update(pending, "late".into(), true));
        assert!(slot.update(reloaded, "current".into(), true));
        assert_eq!(slot.attempt.as_deref(), Some("current"));
    }
}
