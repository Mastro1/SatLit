import streamlit as st
import sys
from pathlib import Path

# Add project root to path
root_path = Path(__file__).parent.parent.parent
sys.path.append(str(root_path))
from src.infrastructure.utils.network import prefer_ipv4
prefer_ipv4()  # before any network call; see module docstring
from src.infrastructure.configuration.SettingsService import SettingsService
from src.infrastructure.update.UpdateChecker import UpdateChecker
from src.interface import background, sidebar, main_panel
# Page Configuration
st.set_page_config(
    page_title="SatLit",
    page_icon="assets/favicon.png",
    layout="wide",
    initial_sidebar_state="expanded",
)

@st.cache_resource(show_spinner=False)
def _update_check():
    """git fetch once per server process (not per page refresh): a release rarely lands mid-run."""
    return background.submit(UpdateChecker().check_for_updates)


def main():
    """Main application loop."""
    
    # Initialize Services
    settings_service = SettingsService()

    # Update check runs in the background, once per app start
    if 'update_checker' not in st.session_state:
        st.session_state['update_checker'] = UpdateChecker()
    update = st.session_state['update_future'] = _update_check()
    if update.done() and 'update_info' not in st.session_state:
        st.session_state['update_info'] = update.result()

    # Start task notifications (cached: runs once per server process)
    main_panel.get_task_watcher()

    # Render Interface
    sidebar.render(settings_service)
    main_panel.render(settings_service)

    # Startup jobs still running: rerun once they finish so their results show.
    if background.pending('gee_future') or background.pending('update_future'):
        background.rerun_when_done('gee_future', 'update_future')

if __name__ == "__main__":
    main()
