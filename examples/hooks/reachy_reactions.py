#!/usr/bin/env python3
"""Make Reachy Mini react while Claude Code thinks and runs commands.

As a hook (JSON on stdin) it only records what Claude is doing, so it never
slows Claude down. A single detached process (`--animate`) reads that state and
moves the robot through its daemon's HTTP API.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROBOT_HOST = os.environ.get("REACHY_HOST", "reachy-mini.local")
ROBOT_URL = f"http://{ROBOT_HOST}:8000/api"

STATE_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", Path.home() / ".cache")) / "reachy-thinking"
LOCK_PATH = STATE_DIR / "animator.lock"
QUIET_PATH = STATE_DIR / "quiet_until"
GESTURE_PATH = STATE_DIR / "gesture"
LOG_PATH = STATE_DIR / "animator.log"

# Ignore a session that has been silent for this long, e.g. after a crash
STALE_SECONDS = 15 * 60
# Leave the robot alone this long after a Reachy MCP tool, whose moves are queued
QUIET_SECONDS = 8.0
# Drop a gesture that could not be played within this time
GESTURE_MAX_AGE_SECONDS = 4.0
POLL_SECONDS = 0.1
# Below this head height (m) the robot is folded in its sleep pose
SLEEP_HEAD_HEIGHT = -0.03

THINKING_EVENTS = {"UserPromptSubmit", "PostToolUse", "PostToolUseFailure"}
FINISHED_EVENTS = {"Stop", "StopFailure", "Interrupt", "SessionEnd"}

# (roll, pitch, yaw) in rad, (right, left) antennas in rad, duration in s
THINKING_POSES = [
    ((0.16, -0.12, 0.18), (0.35, -0.10), 1.6),
    ((0.18, -0.16, 0.22), (0.05, -0.35), 1.2),
    ((-0.04, -0.05, 0.00), (0.20, -0.20), 1.4),
    ((-0.16, -0.12, -0.18), (0.10, -0.35), 1.6),
    ((-0.18, -0.16, -0.22), (0.35, -0.05), 1.2),
    ((0.04, 0.06, 0.00), (0.20, -0.20), 1.4),
]
# Short reactions, played once and to the end even if the command is instant
GESTURES = {
    # Lean in, antennas up: a shell command is starting
    "command": [((0.0, 0.14, 0.0), (0.45, -0.45), 0.5), ((0.0, 0.04, 0.0), (0.0, 0.0), 0.5)],
    # Look down and scan from side to side
    "read": [((0.0, 0.18, 0.16), (0.1, -0.1), 0.6), ((0.0, 0.18, -0.16), (0.1, -0.1), 0.8)],
    # Look down, antennas tapping in turn like typing hands
    "write": [
        ((0.05, 0.20, 0.0), (0.4, 0.0), 0.4),
        ((-0.05, 0.20, 0.0), (0.0, -0.4), 0.4),
        ((0.05, 0.20, 0.0), (0.4, 0.0), 0.4),
    ],
    # Gaze up and away: the web, or a subagent
    "search": [((0.08, -0.20, 0.25), (0.3, -0.3), 0.8), ((-0.08, -0.20, -0.25), (0.3, -0.3), 1.0)],
    # Tilted head: waiting for an answer
    "ask": [((0.25, -0.05, 0.0), (0.5, -0.1), 0.7)],
    # Head shake with drooping antennas
    "failure": [
        ((0.0, 0.12, 0.20), (0.7, -0.7), 0.4),
        ((0.0, 0.12, -0.20), (0.7, -0.7), 0.4),
        ((0.0, 0.15, 0.0), (0.7, -0.7), 0.4),
    ],
    # Two nods
    "done": [
        ((0.0, 0.18, 0.0), (0.2, -0.2), 0.35),
        ((0.0, -0.06, 0.0), (0.0, 0.0), 0.35),
        ((0.0, 0.18, 0.0), (0.2, -0.2), 0.35),
    ],
}
TOOL_GESTURES = {
    "Bash": "command",
    "Read": "read",
    "Grep": "read",
    "Glob": "read",
    "Edit": "write",
    "Write": "write",
    "NotebookEdit": "write",
    "WebFetch": "search",
    "WebSearch": "search",
    "Agent": "search",
    "AskUserQuestion": "ask",
}
NEUTRAL_POSE = ((0.0, 0.0, 0.0), (0.0, 0.0), 0.8)


def call_robot(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"{ROBOT_URL}{path}", data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=3) as response:
        return json.load(response)


def start_move(pose):
    (roll, pitch, yaw), antennas, duration = pose
    return call_robot(
        "/move/goto",
        {
            "head_pose": {"x": 0, "y": 0, "z": 0, "roll": roll, "pitch": pitch, "yaw": yaw},
            "antennas": list(antennas),
            "duration": duration,
        },
    )


def cancel_move(move):
    try:
        call_robot("/move/stop", move)
    except OSError:
        # The move had already finished
        pass


def is_robot_awake():
    state = call_robot("/state/full")
    return state["control_mode"] == "enabled" and state["head_pose"]["z"] > SLEEP_HEAD_HEIGHT


def read_phases():
    phases = set()
    for path in STATE_DIR.glob("*.phase"):
        try:
            if time.time() - path.stat().st_mtime < STALE_SECONDS:
                phases.add(path.read_text())
        except FileNotFoundError:
            pass
    return phases


def is_quiet():
    try:
        return time.time() < float(QUIET_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return False


def is_robot_busy():
    """Whether a Reachy MCP tool is using the robot."""
    return "robot_tool" in read_phases() or is_quiet()


def request_gesture(name):
    write_atomically(GESTURE_PATH, name)


def take_gesture():
    try:
        age = time.time() - GESTURE_PATH.stat().st_mtime
        name = GESTURE_PATH.read_text()
        GESTURE_PATH.unlink()
    except FileNotFoundError:
        return None
    return name if age < GESTURE_MAX_AGE_SECONDS else None


def write_atomically(path, text):
    temporary_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary_path.write_text(text)
    temporary_path.replace(path)


def try_lock():
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    return lock_file


def start_animator():
    lock_file = try_lock()
    if lock_file is None:
        # Already running
        return
    lock_file.close()
    with open(LOG_PATH, "w") as log_file:
        subprocess.Popen(
            [sys.executable, __file__, "--animate"],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
        )


def handle_event(event):
    # Subagents share the session id, but only the main conversation counts
    if event.get("agent_id"):
        return

    name = event.get("hook_event_name")
    tool_name = event.get("tool_name", "")
    is_robot_tool = tool_name.startswith("mcp__reachy")
    phase_path = STATE_DIR / f"{Path(event.get('session_id', 'unknown')).name}.phase"

    if name in FINISHED_EVENTS:
        phase_path.unlink(missing_ok=True)
        if name == "Stop":
            request_gesture("done")
            start_animator()
        return

    if name in THINKING_EVENTS:
        if is_robot_tool:
            write_atomically(QUIET_PATH, str(time.time() + QUIET_SECONDS))
        elif name == "PostToolUseFailure":
            request_gesture("failure")
        write_atomically(phase_path, "thinking")
    elif is_robot_tool:
        write_atomically(phase_path, "robot_tool")
    else:
        write_atomically(phase_path, "working")
        request_gesture(TOOL_GESTURES.get(tool_name, "command"))
    start_animator()


def play_pose(pose, should_stop):
    """Play one pose, or return False if the robot fell asleep meanwhile."""
    # Targets sent while the motors are off would make the robot jump later
    if not is_robot_awake():
        print("😴 Reachy is asleep, leaving it alone")
        return False
    move = start_move(pose)
    end_time = time.monotonic() + pose[2]
    while time.monotonic() < end_time:
        time.sleep(POLL_SECONDS)
        if should_stop():
            cancel_move(move)
            break
    return True


def animate():
    lock_file = try_lock()
    if lock_file is None:
        return

    pose_index = 0
    is_posed = False
    while True:
        phases = read_phases()
        if is_robot_busy():
            # Its own moves replace our pose
            is_posed = False
            if not phases:
                return
            time.sleep(POLL_SECONDS)
        elif gesture := take_gesture():
            is_posed = True
            for pose in GESTURES[gesture]:
                if is_robot_busy():
                    break
                if not play_pose(pose, is_robot_busy):
                    return
        elif "thinking" in phases:
            is_posed = True
            pose = THINKING_POSES[pose_index % len(THINKING_POSES)]
            pose_index += 1
            # Any change of activity interrupts the slow thinking sway
            if not play_pose(
                pose,
                lambda: is_robot_busy()
                or GESTURE_PATH.exists()
                or "thinking" not in read_phases(),
            ):
                return
        elif phases:
            # A command is running: hold the pose
            time.sleep(POLL_SECONDS)
        elif is_posed:
            is_posed = False
            if not play_pose(NEUTRAL_POSE, lambda: is_robot_busy() or bool(read_phases())):
                return
        else:
            return


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if "--animate" in sys.argv:
        try:
            animate()
        except OSError as error:
            print(f"⚠️ Reachy is unreachable at {ROBOT_URL}: {error}")
    else:
        handle_event(json.load(sys.stdin))


if __name__ == "__main__":
    main()
