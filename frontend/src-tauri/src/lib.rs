use std::{
    io::{self, Read, Write},
    net::{SocketAddr, TcpStream},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};

#[cfg(debug_assertions)]
use std::path::PathBuf;

use tauri::{Manager, RunEvent};
use tauri_plugin_shell::{
    process::{CommandChild, CommandEvent},
    ShellExt,
};

const STARTUP_TIMEOUT: Duration = Duration::from_secs(30);

fn backend_address() -> SocketAddr {
    SocketAddr::from(([127, 0, 0, 1], 8000))
}

struct BackendState {
    child: Mutex<Option<CommandChild>>,
}

fn ensure_api_port_is_available() -> io::Result<()> {
    if TcpStream::connect_timeout(&backend_address(), Duration::from_millis(150)).is_ok() {
        return Err(io::Error::new(
            io::ErrorKind::AddrInUse,
            "Local AI Workspace could not start because port 8000 is already in use.",
        ));
    }
    Ok(())
}

fn backend_health_check() -> bool {
    let Ok(mut stream) =
        TcpStream::connect_timeout(&backend_address(), Duration::from_millis(250))
    else {
        return false;
    };

    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let request = b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:8000\r\nConnection: close\r\n\r\n";
    if stream.write_all(request).is_err() {
        return false;
    }

    let mut response = [0_u8; 512];
    let Ok(read) = stream.read(&mut response) else {
        return false;
    };
    String::from_utf8_lossy(&response[..read])
        .lines()
        .next()
        .is_some_and(|line| line.contains(" 200 "))
}

fn wait_for_backend(exited: &AtomicBool) -> io::Result<()> {
    let deadline = Instant::now() + STARTUP_TIMEOUT;
    while Instant::now() < deadline {
        if exited.load(Ordering::Acquire) {
            return Err(io::Error::new(
                io::ErrorKind::ConnectionAborted,
                "The Local AI Workspace backend exited before becoming ready.",
            ));
        }
        if backend_health_check() {
            return Ok(());
        }
        thread::sleep(Duration::from_millis(200));
    }

    Err(io::Error::new(
        io::ErrorKind::TimedOut,
        "The Local AI Workspace backend did not become ready within 30 seconds.",
    ))
}

fn start_backend(app: &mut tauri::App) -> Result<Arc<AtomicBool>, Box<dyn std::error::Error>> {
    ensure_api_port_is_available()?;

    #[cfg(debug_assertions)]
    let command = {
        let backend_directory =
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../backend");
        let virtual_environment_python = if cfg!(windows) {
            backend_directory.join(".venv/Scripts/python.exe")
        } else {
            backend_directory.join(".venv/bin/python")
        };
        let program = if virtual_environment_python.is_file() {
            virtual_environment_python.into_os_string()
        } else if cfg!(windows) {
            "python".into()
        } else {
            "python3".into()
        };

        app.shell()
            .command(program)
            .arg("desktop_server.py")
            .current_dir(backend_directory)
            .env("PYTHONUNBUFFERED", "1")
    };

    #[cfg(not(debug_assertions))]
    let command = app.shell().sidecar("workspace-backend")?;

    let (mut events, child) = command.set_process_group(true).kill_on_drop(true).spawn()?;
    let exited = Arc::new(AtomicBool::new(false));
    app.manage(BackendState {
        child: Mutex::new(Some(child)),
    });

    let monitor_exited = Arc::clone(&exited);
    tauri::async_runtime::spawn(async move {
        while let Some(event) = events.recv().await {
            if let CommandEvent::Terminated(_) = event {
                monitor_exited.store(true, Ordering::Release);
                return;
            }
        }
        monitor_exited.store(true, Ordering::Release);
    });

    wait_for_backend(&exited)?;
    Ok(exited)
}

fn stop_backend(app: &tauri::AppHandle) {
    let state = app.state::<BackendState>();
    let mut child_slot = state
        .child
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());

    if let Some(child) = child_slot.take() {
        let _ = child.kill();
    }
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .setup(|app| {
            start_backend(app)?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build Local AI Workspace desktop host");

    app.run(|app_handle, event| {
        if let RunEvent::Exit = event {
            stop_backend(app_handle);
        }
    });
}
