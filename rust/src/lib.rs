//! Savvy core - a small, fast Rust voice-first computer-use engine.
//! Zero dependencies: grammar, gate, decider, session state, perception
//! diffing, receipts and MCP server building blocks.

pub mod approval;
pub mod approval_summary;
pub mod decider;
pub mod devices;
pub mod executor;
pub mod gate;
pub mod grammar;
pub mod identity;
pub mod instant;
pub mod mcp_session;
pub mod mcp_tools;
pub mod perception;
pub mod providers;
pub mod readback;
pub mod receipts;
pub mod session;
pub mod session_log;
pub mod sha256;
pub mod verify;
pub mod voice;

pub const VERSION: &str = "0.2.0";
