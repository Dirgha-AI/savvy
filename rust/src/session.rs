//! Enum-only session state machine + governed worker + admission bound.
//! States and events are fixed codes; a side effect runs only after the gate.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SessionState {
    Idle,
    NoticePending,
    ConsentPending,
    Listening,
    Planning,
    Acting,
    ApprovalPending,
    Verifying,
    Done,
    Failed,
    Stopped,
}

fn next_state(state: SessionState, event: &str) -> Option<SessionState> {
    use SessionState::*;
    Some(match (state, event) {
        (Idle, "session.start") => NoticePending,
        (NoticePending, "notice.ack") => ConsentPending,
        (ConsentPending, "consent.granted") => Listening,
        (ConsentPending, "consent.denied") => Stopped,
        (Listening, "speech.heard") => Planning,
        (Listening, "session.stop") => Stopped,
        (Planning, "plan.ready") => Acting,
        (Planning, "approval.required") => ApprovalPending,
        (Planning, "plan.failed") => Failed,
        (Acting, "action.done") => Verifying,
        (Acting, "approval.required") => ApprovalPending,
        (Acting, "session.stop") => Stopped,
        (ApprovalPending, "approval.granted") => Acting,
        (ApprovalPending, "approval.denied") => Stopped,
        (Verifying, "verify.passed") => Done,
        (Verifying, "verify.failed") => Failed,
        (Verifying, "session.stop") => Stopped,
        (Done | Failed | Stopped, "session.reset") => Idle,
        _ => return None,
    })
}

#[derive(Debug, Clone)]
pub struct SessionMachine {
    pub state: SessionState,
    pub superseded_count: u32,
}

impl Default for SessionMachine {
    fn default() -> Self {
        Self { state: SessionState::Idle, superseded_count: 0 }
    }
}

impl SessionMachine {
    pub fn transition(&mut self, event: &str) -> Result<SessionState, String> {
        match next_state(self.state, event) {
            Some(s) => {
                self.state = s;
                Ok(s)
            }
            None => Err(format!("{:?} --{event:?}--> undefined", self.state)),
        }
    }

    /// User interrupt: STOPPED from any non-terminal state, including
    /// `ApprovalPending`, so an interrupt is never refused mid-task. A
    /// terminal session stays put and returns false. Mirrors
    /// `savvy.session.SessionMachine.stop`.
    pub fn stop(&mut self) -> bool {
        if self.terminal() {
            return false;
        }
        self.state = SessionState::Stopped;
        true
    }

    /// Spoken correction mid-task: cancel unfinished plan, back to listening.
    pub fn supersede(&mut self) -> bool {
        if matches!(self.state, SessionState::Planning | SessionState::Acting | SessionState::ApprovalPending) {
            self.state = SessionState::Listening;
            self.superseded_count += 1;
            true
        } else {
            false
        }
    }

    pub fn terminal(&self) -> bool {
        matches!(self.state, SessionState::Done | SessionState::Failed | SessionState::Stopped)
    }
}

pub struct Admission {
    pub limit: usize,
    pub active: usize,
}

impl Admission {
    pub fn new(limit: usize) -> Self {
        Self { limit: limit.max(1), active: 0 }
    }
    pub fn acquire(&mut self) -> bool {
        if self.active >= self.limit {
            return false;
        }
        self.active += 1;
        true
    }
    pub fn release(&mut self) {
        self.active = self.active.saturating_sub(1);
    }
}

/// Policy gate callback: `(action, state, event) -> allowed`.
pub type GateFn<'a> = &'a dyn Fn(&str, &SessionState, &str) -> bool;

/// Governed executor: disabled never runs; dry-run never runs; live runs only
/// when the gate returns literal true.
pub struct Worker {
    pub mode: String,
}

impl Worker {
    pub fn execute<T>(
        &self,
        action: &str,
        state: SessionState,
        event: &str,
        gate: Option<GateFn<'_>>,
        f: impl FnOnce() -> T,
    ) -> Result<Option<T>, String> {
        match self.mode.as_str() {
            "disabled" => Err("savvy disabled: no side effects".into()),
            "dry-run" => Ok(None),
            "live" => match gate {
                Some(g) if g(action, &state, event) => Ok(Some(f())),
                _ => Err("policy gate did not return literal True".into()),
            },
            other => Err(format!("unknown mode {other:?}")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn happy_path_and_supersede() {
        let mut m = SessionMachine::default();
        for ev in ["session.start", "notice.ack", "consent.granted", "speech.heard", "plan.ready", "action.done", "verify.passed"] {
            m.transition(ev).unwrap();
        }
        assert_eq!(m.state, SessionState::Done);
        assert!(m.terminal());

        let mut m = SessionMachine::default();
        for ev in ["session.start", "notice.ack", "consent.granted", "speech.heard", "plan.ready"] {
            m.transition(ev).unwrap();
        }
        assert!(m.supersede());
        assert_eq!(m.state, SessionState::Listening);
        assert_eq!(m.superseded_count, 1);
        assert!(!m.supersede());
    }

    #[test]
    fn fail_closed_worker() {
        let w = Worker { mode: "live".into() };
        assert!(w.execute("a", SessionState::Acting, "e", None, || 1).is_err());
        let yes = |_: &str, _: &SessionState, _: &str| true;
        assert_eq!(w.execute("a", SessionState::Acting, "e", Some(&yes), || 42).unwrap(), Some(42));
        let dry = Worker { mode: "dry-run".into() };
        assert_eq!(dry.execute("a", SessionState::Acting, "e", None, || panic!("must not run")).unwrap(), None);
    }
}
