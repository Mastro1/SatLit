import sys
import subprocess
from pathlib import Path

def run_in_venv():
    """Start again with the project's own Python, finishing an interrupted install first."""
    import install

    root = Path(__file__).parent
    if install.INCOMPLETE.exists():
        print("The last installation did not finish. Resuming it...", flush=True)
        code = subprocess.call([sys.executable, str(root / "install.py"), "--from-runbat"])
        if code:
            sys.exit(code)
    elif Path(sys.prefix) == install.VENV_DIR or not install.get_venv_python().exists():
        sys.exit("SatLit is not installed correctly. Run install.py first, then try again.")
    try:
        sys.exit(subprocess.call([str(install.get_venv_python()), str(root / "run.py"), *sys.argv[1:]]))
    except KeyboardInterrupt:
        sys.exit(0)


def main():
    if (Path(__file__).parent / ".venv" / ".install-incomplete").exists():
        run_in_venv()
    try:
        from streamlit.web import cli as stcli
    except ModuleNotFoundError:  # started with the system Python instead of the venv's
        run_in_venv()

    # Resolve the path to the streamlit app
    app_path = Path(__file__).parent / "src" / "interface" / "app.py"
    
    # Check if the file exists
    if not app_path.exists():
        print(f"Error: Could not find Streamlit app at {app_path}")
        sys.exit(1)

    # Set up sys.argv to mimic "streamlit run src/interface/app.py [args]"
    sys.argv = ["streamlit", "run", str(app_path)] + sys.argv[1:]
    
    # Execute streamlit
    import threading
    import time

    def print_delayed_message():
        time.sleep(1.5)
        print("\nPress Ctrl+C to exit")

    threading.Thread(target=print_delayed_message, daemon=True).start()
    sys.exit(stcli.main())

if __name__ == "__main__":
    main()
