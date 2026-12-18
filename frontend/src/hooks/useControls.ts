import { useCallback, useEffect, useRef, useState } from "react";

/* ─────────────────────────────────────────────────────────── */
/*  Shared types                                               */
export type ControlMode = "inc" | "abs" | "mouse";

export interface Axes {
  throttle: number;  // -1 … +1  (down / up)
  yaw:      number;  // -1 … +1  (left / right)
  pitch:    number;  // -1 … +1  (back / fwd)
  roll:     number;  // -1 … +1  (left / right)
}

export interface CommandCapabilities {
  takeoff: boolean;
  land: boolean;
  estop: boolean;
  camera_tilt: boolean;
  camera_switch: boolean;
  speed_control: boolean;
  calibrate: boolean;
  trim: boolean;
}

export type SpeedTier = 0 | 1 | 2;
export type CameraTiltDirection = -1 | 0 | 1;
/* ─────────────────────────────────────────────────────────── */

export function useControls() {
  const API_BASE_URL = "http://localhost:8000";

  /* ------- state refs (mutable) ------- */
  const axesRef = useRef<Axes>({ throttle: 0, yaw: 0, pitch: 0, roll: 0 });
  const modeRef = useRef<ControlMode>("inc");
  const cameraTiltDirectionRef = useRef<CameraTiltDirection>(0);

  /* ------- NEW: websocket ref & lifecycle ------- */
  const ws = useRef<WebSocket | null>(null);
  
  /* ------- Plugin state (event-driven) ------- */
  const pluginRunningRef = useRef<boolean>(false);
  const stoppedPluginOnceRef = useRef<boolean>(false);    // rate-limit stop calls per burst

  // Open WS once on mount, close on unmount
  useEffect(() => {
    ws.current = new WebSocket("ws://localhost:8000/ws");
    return () => {
      ws.current?.close();
      ws.current = null;
    };
  }, []);

  // Listen for plugin start/stop events (dispatched from usePlugins and auto-stop)
  useEffect(() => {
    const onStart = () => { pluginRunningRef.current = true; };
    const onStop  = () => { pluginRunningRef.current = false; stoppedPluginOnceRef.current = false; };
    window.addEventListener('plugin:running', onStart as EventListener);
    window.addEventListener('plugin:stopped', onStop as EventListener);
    return () => {
      window.removeEventListener('plugin:running', onStart as EventListener);
      window.removeEventListener('plugin:stopped', onStop as EventListener);
    };
  }, []);

  /* ------- state that triggers re-renders ------- */
  const [axes,  setAxes]  = useState<Axes>(axesRef.current);
  const [mode,  setModeSt] = useState<ControlMode>("inc");
  const [gamepadConnected, setGamepadConnected] = useState<boolean>(false);
  const [droneType, setDroneType] = useState<string>("unknown");
  const [commandCapabilities, setCommandCapabilities] = useState<CommandCapabilities>({
    takeoff: true,
    land: true,
    estop: true,
    camera_tilt: false,
    camera_switch: false,
    speed_control: false,
    calibrate: false,
    trim: false,
  });
  const [speedTier, setSpeedTierSt] = useState<SpeedTier>(2);
  const [cameraTiltDirection, setCameraTiltDirectionSt] = useState<CameraTiltDirection>(0);

  // Track previous gamepad status to avoid spam
  const prevGamepadStatus = useRef<boolean>(false);

  /* make setMode update both the ref (for hooks) and the state (for UI) */
  const setMode = useCallback((m: ControlMode) => {
    modeRef.current = m;
    setModeSt(m);
  }, []);

  useEffect(() => {
    let cancelled = false;

    const fetchCapabilities = async () => {
      try {
        const response = await fetch(`${API_BASE_URL}/capabilities`);
        if (!response.ok) return;
        const data = await response.json();
        if (cancelled) return;

        setDroneType(data?.drone_type ?? "unknown");
        setCommandCapabilities({
          takeoff: Boolean(data?.commands?.takeoff),
          land: Boolean(data?.commands?.land),
          estop: Boolean(data?.commands?.estop),
          camera_tilt: Boolean(data?.commands?.camera_tilt),
          camera_switch: Boolean(data?.commands?.camera_switch),
          speed_control: Boolean(data?.commands?.speed_control),
          calibrate: Boolean(data?.commands?.calibrate),
          trim: Boolean(data?.commands?.trim),
        });
      } catch {
        // Keep optimistic defaults when the backend is temporarily unavailable.
      }
    };

    fetchCapabilities();
    return () => {
      cancelled = true;
    };
  }, []);

  /* --------------- gamepad detection --------------- */
  useEffect(() => {
    const checkGamepad = () => {
      const gamepads = navigator.getGamepads();
      const hasGamepad = Array.from(gamepads).some(gp => gp !== null && gp.connected);
      
      // Only log when status changes
      if (hasGamepad !== prevGamepadStatus.current) {
        console.log(`Gamepad ${hasGamepad ? 'connected' : 'disconnected'}`);
        if (hasGamepad) {
          const connectedGamepads = Array.from(gamepads).filter(gp => gp !== null);
          console.log('Connected gamepads:', connectedGamepads.map(gp => gp?.id));
        }
        prevGamepadStatus.current = hasGamepad;
      }
      
      setGamepadConnected(hasGamepad);
    };

    // Check initially
    checkGamepad();

    // Listen for gamepad connect/disconnect events
    const handleGamepadConnected = () => checkGamepad();
    const handleGamepadDisconnected = () => checkGamepad();

    window.addEventListener('gamepadconnected', handleGamepadConnected);
    window.addEventListener('gamepaddisconnected', handleGamepadDisconnected);

    // Also poll periodically since some browsers don't fire events reliably
    const pollInterval = setInterval(checkGamepad, 1000);

    return () => {
      window.removeEventListener('gamepadconnected', handleGamepadConnected);
      window.removeEventListener('gamepaddisconnected', handleGamepadDisconnected);
      clearInterval(pollInterval);
    };
  }, []);

  /* --------------- keyboard (incremental) --------------- */
  useEffect(() => {
    if (modeRef.current !== "inc") return;           // ignore when in abs mode

    const map: Record<string, { axis: keyof Axes; dir: -1 | 1 }> = {
      w:          { axis: "pitch",    dir: +1 },
      s:          { axis: "pitch",    dir: -1 },
      a:          { axis: "roll",     dir: -1 },
      d:          { axis: "roll",     dir: +1 },
      ArrowUp:    { axis: "throttle", dir: +1 },
      ArrowDown:  { axis: "throttle", dir: -1 },
      ArrowLeft:  { axis: "yaw",      dir: -1 },
      ArrowRight: { axis: "yaw",      dir: +1 },
    };

    const down = (e: KeyboardEvent) => {
      const m = map[e.key];
      if (!m) return;
      axesRef.current[m.axis] = m.dir;
      setAxes({ ...axesRef.current });

      // If any plugin is running and user provides input → stop plugin once
      maybeStopPluginOnUserInput();
    };

    const up = (e: KeyboardEvent) => {
      const m = map[e.key];
      if (!m) return;
      if (axesRef.current[m.axis] === m.dir) {
        axesRef.current[m.axis] = 0;
        setAxes({ ...axesRef.current });
      }
    };

    window.addEventListener("keydown", down);
    window.addEventListener("keyup",   up);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup",   up);
    };
  }, [mode]);      // re-run effect when mode flips

  /* --------------- camera tilt keyboard hold ---------------- */
  useEffect(() => {
    if (!commandCapabilities.camera_tilt) {
      cameraTiltDirectionRef.current = 0;
      setCameraTiltDirectionSt(0);
      return;
    }

    const map: Record<string, CameraTiltDirection> = {
      PageUp: 1,
      PageDown: -1,
    };

    const down = (e: KeyboardEvent) => {
      const direction = map[e.key];
      if (!direction) return;
      e.preventDefault();
      cameraTiltDirectionRef.current = direction;
      setCameraTiltDirectionSt(direction);
      maybeStopPluginOnUserInput();
    };

    const up = (e: KeyboardEvent) => {
      const direction = map[e.key];
      if (!direction) return;
      e.preventDefault();
      if (cameraTiltDirectionRef.current === direction) {
        cameraTiltDirectionRef.current = 0;
        setCameraTiltDirectionSt(0);
      }
    };

    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
    };
  }, [commandCapabilities.camera_tilt]);

  /* --------------- Xbox-360 game-pad (absolute) --------- */
  useEffect(() => {
    if (modeRef.current !== "abs") return;          // ignore when in inc mode

    const DEADZONE = 0.15; // Adjust this value as needed
    let raf = 0;

    const applyDeadzone = (value: number): number => {
      return Math.abs(value) < DEADZONE ? 0 : value;
    };

    const poll = () => {
      const gp = navigator.getGamepads()[0] as Gamepad | null;
      if (gp) {
        /* Xbox-360 / Chrome mapping -------------------------------------
           Left  stick: axes[0] (X)  axes[1] (Y)
           Right stick: axes[2] (X)  axes[3] (Y)
           Positive Y is *down*  → invert for throttle / pitch
        ------------------------------------------------------------------*/
        axesRef.current.roll     = applyDeadzone(gp.axes[0]);     // left X
        axesRef.current.pitch    = applyDeadzone(-gp.axes[1]);    // left Y  (forward == -1)
        axesRef.current.yaw      = applyDeadzone(gp.axes[2]);     // right X
        axesRef.current.throttle = applyDeadzone(-gp.axes[3]);    // right Y (up == +1)
        setAxes({ ...axesRef.current });

        // Stop plugin when the first non-zero user sticks are detected
        if (Math.abs(axesRef.current.roll) > 0 || Math.abs(axesRef.current.pitch) > 0 ||
            Math.abs(axesRef.current.yaw)  > 0 || Math.abs(axesRef.current.throttle) > 0) {
          maybeStopPluginOnUserInput();
        }
      }
      raf = requestAnimationFrame(poll);
    };
    raf = requestAnimationFrame(poll);
    return () => cancelAnimationFrame(raf);
  }, [mode]);

  /* ---------- TrackPoint / Mouse (relative) ------------------ */
  useEffect(() => {
    if (modeRef.current !== "mouse") return;

    const sensitivity = 0.015;      // tune to taste for TrackPoint
    const decay       = 0.90;       // spring-back to centre when idle
    const axesState = axesRef.current;
    let rafId = 0;

    /* convert mouse deltas → roll / pitch  (-y = pitch forward) */
    const onMove = (e: MouseEvent) => {
      axesRef.current.roll  = Math.max(-1, Math.min(1, axesRef.current.roll  +  e.movementX * sensitivity));
      axesRef.current.pitch = Math.max(-1, Math.min(1, axesRef.current.pitch - e.movementY * sensitivity));
      setAxes({ ...axesRef.current });
      
      // Stop plugin when user moves mouse/trackpoint
      if (Math.abs(e.movementX) > 0 || Math.abs(e.movementY) > 0) {
        maybeStopPluginOnUserInput();
      }
    };

    /* gentle recentre so sticks don't stay deflected forever */
    const tick = () => {
      axesRef.current.roll  *= decay;
      axesRef.current.pitch *= decay;
      if (Math.abs(axesRef.current.roll)  < 0.001) axesRef.current.roll  = 0;
      if (Math.abs(axesRef.current.pitch) < 0.001) axesRef.current.pitch = 0;
      setAxes({ ...axesRef.current });
      rafId = requestAnimationFrame(tick);
    };

    /* when we lose pointer-lock (Esc, window blur, etc.) fall back to keyboard */
    const onLockChange = () => {
      if (document.pointerLockElement === null) {
        setMode("inc");
      }
    };

    window.addEventListener("mousemove",        onMove);
    document.addEventListener("pointerlockchange", onLockChange);
    rafId = requestAnimationFrame(tick);

    return () => {
      window.removeEventListener("mousemove", onMove);
      document.removeEventListener("pointerlockchange", onLockChange);
      cancelAnimationFrame(rafId);
      axesState.roll = 0;
      axesState.pitch = 0;
      setAxes((prev) => ({ ...prev, roll: 0, pitch: 0 }));
    };
  }, [mode, setMode]);

  /* ----------- network TX 30 Hz (treat mouse as "abs") ------- */
  useEffect(() => {
    const interval = setInterval(() => {
      if (ws.current?.readyState !== WebSocket.OPEN) return;

      // COMPLETELY suppress all transmissions when any plugin is running
      // This prevents frontend from overwriting plugin commands
      if (pluginRunningRef.current) return;

      ws.current.send(JSON.stringify({
        type: "axes",
        mode: modeRef.current,
        camera_tilt_direction: cameraTiltDirectionRef.current,
        ...axesRef.current,
      }));
    }, 1000 / 30);
    return () => clearInterval(interval);
  }, []);

  /* ------------- helpers / commands ------------------------- */
  const sendCommand = (type: string, payload = {}) => {
    if (ws.current?.readyState === WebSocket.OPEN) {
      ws.current.send(JSON.stringify({ type, ...payload }));
    } else {
      console.warn("Cannot send command, WebSocket not open.");
    }
  };

  const maybeStopPluginOnUserInput = async () => {
    if (!pluginRunningRef.current || stoppedPluginOnceRef.current) return;
    try {
      // Stop all running plugins for simplicity
      const res = await fetch(`${API_BASE_URL}/plugins`);
      // If plugins are disabled on backend, nothing to stop.
      if (res.status === 404) return;
      if (!res.ok) return;
      const data = await res.json();
      const running: string[] = data?.running ?? [];
      await Promise.all(running.map((name) => fetch(`${API_BASE_URL}/plugins/${name}/stop`, { method: 'POST' })));
      stoppedPluginOnceRef.current = true;
      pluginRunningRef.current = false;
      // notify UI to flip OFF without polling
      window.dispatchEvent(new CustomEvent('plugin:stopped'));
    } catch {
      // Ignore errors when stopping plugins (fire-and-forget)
    }
  };

  const takeOff = () => sendCommand("takeoff");
  const land    = () => sendCommand("land");
  const emergencyStop = () => sendCommand("estop");
  const calibrate = () => {
    if (window.confirm("Gyro calibrate: drone on a flat floor, motors OFF?")) sendCommand("calibrate");
  };
  const setSpeedIndex = useCallback((speedIndex: number) => {
    sendCommand("set_speed_index", { speed_index: speedIndex });
  }, []);
  const setSpeedTier = useCallback((tier: SpeedTier) => {
    setSpeedTierSt(tier);
    setSpeedIndex(tier);
  }, [setSpeedIndex]);
  const setCameraTiltDirection = (direction: CameraTiltDirection) => {
    if (!commandCapabilities.camera_tilt) return;
    cameraTiltDirectionRef.current = direction;
    setCameraTiltDirectionSt(direction);
    if (direction !== 0) {
      maybeStopPluginOnUserInput();
    }
  };

  /* ------------- hook return ------------------------------- */
  return {
    axes,
    mode,
    setMode,
    gamepadConnected,
    droneType,
    commandCapabilities,
    takeOff,
    land,
    emergencyStop,
    calibrate,
    setSpeedIndex,
    speedTier,
    setSpeedTier,
    cameraTiltDirection,
    setCameraTiltDirection,
  };
}
