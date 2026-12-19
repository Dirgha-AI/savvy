//! Device-execution plug: one trait, real and mock transports.
//! The loop renders a `PhoneAction` to an `adb shell` string and hands it to
//! an `Executor`; production wires `AdbExecutor`, tests wire `MockExecutor`,
//! so the same code path is exercised without touching a real device.

use std::io::Read;
use std::process::{Child, Command, Output, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::devices::PhoneAction;

/// Minimal execution transport: run one shell command on the device.
pub trait Executor {
    fn run(&self, command: &str) -> Result<String, String>;
}

/// Test double: records every command and reports success.
#[derive(Default)]
pub struct MockExecutor {
    pub seen: Mutex<Vec<String>>,
    /// Optional simulated transport latency for timeout-path tests.
    pub delay: Option<Duration>,
}

impl MockExecutor {
    pub fn new() -> Self {
        Self::default()
    }

    /// Snapshot of the commands recorded so far.
    pub fn commands(&self) -> Vec<String> {
        self.seen.lock().map(|s| s.clone()).unwrap_or_default()
    }

    /// Timeout test path (no adb): record the command, then report `timeout`
    /// when the simulated delay exceeds `limit`.
    pub fn run_with_deadline(&self, command: &str, limit: Duration) -> Result<String, String> {
        let mut seen = self
            .seen
            .lock()
            .map_err(|_| "mock executor lock poisoned".to_string())?;
        seen.push(command.to_string());
        match self.delay {
            Some(delay) if delay > limit => Err(format!("timeout after {limit:?}")),
            _ => Ok("ok".to_string()),
        }
    }
}

impl Executor for MockExecutor {
    fn run(&self, command: &str) -> Result<String, String> {
        let mut seen = self
            .seen
            .lock()
            .map_err(|_| "mock executor lock poisoned".to_string())?;
        seen.push(command.to_string());
        Ok("ok".to_string())
    }
}

/// Real transport: `adb [-s <serial>] shell <command>`, bounded by `timeout`.
pub struct AdbExecutor {
    pub serial: Option<String>,
    pub timeout: Duration,
}

impl Default for AdbExecutor {
    fn default() -> Self {
        Self { serial: None, timeout: Duration::from_secs(30) }
    }
}

impl AdbExecutor {
    pub fn new(serial: Option<String>) -> Self {
        Self { serial, ..Self::default() }
    }

    /// Constructor with an explicit deadline in milliseconds. The serial can
    /// still be set with struct update syntax:
    /// `AdbExecutor { serial: Some("emulator-5554".into()), ..AdbExecutor::with_timeout(5_000) }`.
    pub fn with_timeout(timeout_ms: u64) -> Self {
        Self { serial: None, timeout: Duration::from_millis(timeout_ms) }
    }

    /// Build (but do not spawn) the adb invocation; tests inspect this.
    /// Always an argv list: no shell, no string concatenation into a command line.
    pub fn command(&self, shell_command: &str) -> Command {
        let mut cmd = Command::new("adb");
        if let Some(serial) = &self.serial {
            cmd.arg("-s").arg(serial);
        }
        cmd.arg("shell").arg(shell_command);
        cmd
    }
}

/// Restrict a child to the environment it actually needs.
///
/// Children must not inherit API keys, tokens or other secrets from the
/// operator's shell, so everything is dropped first and only the transport
/// essentials are restored: `PATH` to find the toolchain, `SystemRoot`
/// (Windows only, required by many programs), the Android SDK location if
/// set, the user's home and the locale.
fn apply_minimal_env(cmd: &mut Command) {
    cmd.env_clear();
    #[cfg(windows)]
    if let Some(root) = std::env::var_os("SystemRoot") {
        cmd.env("SystemRoot", root);
    }
    for key in ["PATH", "ANDROID_HOME", "ANDROID_SDK_ROOT", "HOME", "USERPROFILE", "LANG"] {
        if let Some(value) = std::env::var_os(key) {
            cmd.env(key, value);
        }
    }
}

/// Spawn `program` with `args` (an argv list, never a shell), a minimal
/// environment and piped output, then enforce a hard deadline of `timeout_ms`.
///
/// On expiry the child is killed and reaped, and the error names the timeout
/// and the command, so a hung `adb` can never block the caller forever.
pub fn run_bounded(program: &str, args: &[&str], timeout_ms: u64) -> Result<Output, String> {
    let mut cmd = Command::new(program);
    cmd.args(args);
    apply_minimal_env(&mut cmd);
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let child = cmd.spawn().map_err(|e| format!("failed to run {program}: {e}"))?;
    let label = if args.is_empty() {
        program.to_string()
    } else {
        format!("{program} {}", args.join(" "))
    };
    wait_bounded(child, timeout_ms, &label)
}

/// Drain a spawned child's pipes on reader threads and wait for it with a
/// deadline, polling `try_wait` every 10 ms. On expiry (or a wait error) the
/// child is killed and reaped and the readers are abandoned.
fn wait_bounded(mut child: Child, timeout_ms: u64, label: &str) -> Result<Output, String> {
    // Drain both pipes concurrently: a child that fills a pipe buffer would
    // otherwise block while we poll, and the timeout would fire spuriously.
    let mut stdout = child.stdout.take().expect("stdout is piped");
    let mut stderr = child.stderr.take().expect("stderr is piped");
    let out_thread = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stdout.read_to_end(&mut buf);
        buf
    });
    let err_thread = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stderr.read_to_end(&mut buf);
        buf
    });

    let deadline = Instant::now() + Duration::from_millis(timeout_ms);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    // Do not join the readers: a surviving grandchild could
                    // hold the pipes open and defeat the timeout. They end
                    // when the killed process tree closes its handles.
                    drop(out_thread);
                    drop(err_thread);
                    return Err(format!("timeout after {timeout_ms} ms: {label} did not finish"));
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                drop(out_thread);
                drop(err_thread);
                return Err(format!("failed to wait for {label}: {e}"));
            }
        }
    };

    Ok(Output {
        status,
        stdout: out_thread.join().unwrap_or_default(),
        stderr: err_thread.join().unwrap_or_default(),
    })
}

/// Spawn `cmd` with piped output and enforce `timeout`, returning its stdout
/// as text. Generic helper kept for transports and tests that build their own
/// `Command`; `AdbExecutor::run` goes through `run_bounded` instead.
pub fn run_with_timeout(mut cmd: Command, timeout: Duration) -> Result<String, String> {
    let label = {
        let mut parts = vec![cmd.get_program().to_string_lossy().into_owned()];
        parts.extend(cmd.get_args().map(|a| a.to_string_lossy().into_owned()));
        parts.join(" ")
    };
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let child = cmd.spawn().map_err(|e| format!("failed to run {label}: {e}"))?;
    let output = wait_bounded(child, timeout.as_millis() as u64, &label)?;
    if !output.status.success() {
        return Err(format!(
            "{label} exited with {}: {}",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

impl Executor for AdbExecutor {
    fn run(&self, command: &str) -> Result<String, String> {
        // Derive program and argv from `command()` so exactly one place
        // decides the adb invocation, and it stays an argv list.
        let cmd = self.command(command);
        let program = cmd.get_program().to_string_lossy().into_owned();
        let args: Vec<String> =
            cmd.get_args().map(|a| a.to_string_lossy().into_owned()).collect();
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        let output = run_bounded(&program, &args, self.timeout.as_millis() as u64)?;
        if !output.status.success() {
            return Err(format!(
                "adb exited with {}: {}",
                output.status,
                String::from_utf8_lossy(&output.stderr).trim()
            ));
        }
        Ok(String::from_utf8_lossy(&output.stdout).into_owned())
    }
}

/// Render a phone action for a screen of width x height, ready to execute.
pub fn action_to_shell(action: &PhoneAction, width: i32, height: i32) -> String {
    crate::devices::to_adb(action, width, height)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::devices::from_grammar;
    use crate::grammar::parse_line;

    #[test]
    fn tap_adb_string() {
        let action = PhoneAction::Tap { rx: 500, ry: 250 };
        assert_eq!(action_to_shell(&action, 1080, 2400), "input tap 540 600");
    }

    #[test]
    fn grammar_line_to_mock_execution() {
        let cmd = parse_line("click 500 250", None).unwrap();
        let action = from_grammar(&cmd).unwrap();
        let shell = action_to_shell(&action, 1080, 2400);
        assert_eq!(shell, "input tap 540 600");

        let mock = MockExecutor::new();
        assert_eq!(mock.run(&shell).unwrap(), "ok");
        assert_eq!(mock.commands(), vec!["input tap 540 600".to_string()]);
    }

    #[test]
    fn mock_records_every_command() {
        let mock = MockExecutor::new();
        mock.run("input keyevent 4").unwrap();
        mock.run("input tap 1 2").unwrap();
        assert_eq!(
            mock.commands(),
            vec!["input keyevent 4".to_string(), "input tap 1 2".to_string()]
        );
    }

    #[test]
    fn adb_command_wiring_without_spawning() {
        // Inspect the built Command; never spawn adb in tests.
        let with_serial = AdbExecutor { serial: Some("emulator-5554".into()), ..Default::default() };
        assert_eq!(with_serial.timeout, Duration::from_secs(30));
        let cmd = with_serial.command("input tap 540 600");
        assert_eq!(cmd.get_program(), "adb");
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(args, ["-s", "emulator-5554", "shell", "input tap 540 600"]);

        let no_serial = AdbExecutor { serial: None, timeout: Duration::from_secs(5) };
        let cmd = no_serial.command("input keyevent 4");
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(args, ["shell", "input keyevent 4"]);
    }

    #[test]
    fn with_timeout_constructor_sets_deadline() {
        let exec = AdbExecutor::with_timeout(250);
        assert_eq!(exec.timeout, Duration::from_millis(250));
        assert!(exec.serial.is_none());
        assert_eq!(AdbExecutor::default().timeout, Duration::from_secs(30));
    }

    #[test]
    fn tests_never_invoke_real_adb() {
        // The only Executor exercised in this module is the mock; AdbExecutor
        // is inspected via `command()`, never `run()`.
        let exec: Box<dyn Executor> = Box::new(MockExecutor::new());
        assert_eq!(exec.run("input tap 540 600").unwrap(), "ok");
    }

    /// A child that outlives any sane test timeout; not adb.
    #[cfg(windows)]
    fn sleepy_command() -> std::process::Command {
        let mut cmd = std::process::Command::new("ping");
        cmd.args(["-n", "20", "127.0.0.1"]);
        cmd
    }

    #[cfg(unix)]
    fn sleepy_command() -> std::process::Command {
        let mut cmd = std::process::Command::new("sleep");
        cmd.arg("10");
        cmd
    }

    /// A child that exits immediately with output; not adb.
    #[cfg(windows)]
    fn echo_command() -> std::process::Command {
        let mut cmd = std::process::Command::new("cmd");
        cmd.args(["/C", "echo hello"]);
        cmd
    }

    #[cfg(unix)]
    fn echo_command() -> std::process::Command {
        let mut cmd = std::process::Command::new("echo");
        cmd.arg("hello");
        cmd
    }

    #[test]
    fn timeout_kills_slow_child() {
        let started = Instant::now();
        let err = run_with_timeout(sleepy_command(), Duration::from_millis(300)).unwrap_err();
        assert!(err.contains("timeout"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(5), "kill was not prompt");
    }

    #[test]
    fn fast_child_completes_under_timeout() {
        let out = run_with_timeout(echo_command(), Duration::from_secs(10)).unwrap();
        assert!(out.contains("hello"), "{out:?}");
    }

    #[test]
    fn mock_executor_timeout_path() {
        let mock = MockExecutor { delay: Some(Duration::from_millis(200)), ..Default::default() };
        let err = mock.run_with_deadline("input tap 1 1", Duration::from_millis(50)).unwrap_err();
        assert!(err.contains("timeout"), "{err}");
        assert_eq!(mock.commands(), vec!["input tap 1 1".to_string()]);
        assert_eq!(mock.run_with_deadline("input tap 2 2", Duration::from_secs(1)).unwrap(), "ok");
    }

    /// `which`-style availability probe for the real programs used below.
    fn have(program: &str) -> bool {
        #[cfg(windows)]
        let mut probe = {
            let mut cmd = std::process::Command::new("cmd");
            cmd.args(["/C", "where", program]);
            cmd
        };
        #[cfg(unix)]
        let mut probe = {
            let mut cmd = std::process::Command::new("sh");
            cmd.args(["-c", &format!("command -v {program}")]);
            cmd
        };
        probe
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }

    /// A real program that outlives a 300 ms deadline, per host.
    #[cfg(windows)]
    fn slow_program() -> (&'static str, &'static [&'static str]) {
        // `cmd /c ping -n 5 127.0.0.1` takes about four seconds.
        ("cmd", &["/C", "ping", "-n", "5", "127.0.0.1"])
    }

    #[cfg(unix)]
    fn slow_program() -> (&'static str, &'static [&'static str]) {
        ("sh", &["-c", "sleep 2"])
    }

    /// A real program that exits immediately with output, per host.
    #[cfg(windows)]
    fn fast_program() -> (&'static str, &'static [&'static str]) {
        ("cmd", &["/C", "echo hi"])
    }

    #[cfg(unix)]
    fn fast_program() -> (&'static str, &'static [&'static str]) {
        ("sh", &["-c", "echo hi"])
    }

    #[test]
    fn run_bounded_times_out_slow_child() {
        let (program, args) = slow_program();
        if !have(program) {
            eprintln!("skipping run_bounded_times_out_slow_child: {program} not found");
            return;
        }
        let started = Instant::now();
        let err = run_bounded(program, args, 300).unwrap_err();
        assert!(err.contains("timeout"), "{err}");
        assert!(err.contains("300 ms"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(5), "kill was not prompt");
    }

    #[test]
    fn run_bounded_returns_fast_child_output() {
        let (program, args) = fast_program();
        if !have(program) {
            eprintln!("skipping run_bounded_returns_fast_child_output: {program} not found");
            return;
        }
        let output = run_bounded(program, args, 5_000).unwrap();
        assert!(output.status.success(), "{}", output.status);
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(stdout.contains("hi"), "{stdout:?}");
    }
}
