"""Startup work (GEE connect, update check) that must not block the first render.

Jobs run in a process-wide pool; their Futures live in session_state so each
browser session starts its own once, like the blocking code it replaces.
"""
from concurrent.futures import ThreadPoolExecutor

import streamlit as st

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="satlit-startup")
submit = _POOL.submit


def start_once(key, fn, *args):
    """Submit fn(*args) unless session_state[key] already holds its Future."""
    if key not in st.session_state:
        st.session_state[key] = _POOL.submit(fn, *args)
    return st.session_state[key]


def pending(key) -> bool:
    fut = st.session_state.get(key)
    return fut is not None and not fut.done()


@st.fragment(run_every=1)
def rerun_when_done(*keys):
    """Invisible poller: one full rerun once every listed job has finished."""
    if not any(pending(k) for k in keys):
        st.rerun()
