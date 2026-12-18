import { useControls } from './hooks/useControls';
import { ControlSchemeToggle } from './components/ControlSchemeToggle';
import { VideoFeed } from './components/VideoFeed';
import ControlsOverlay from './components/ControlsOverlay';
import { PluginControls } from './components/PluginControls';
import { DrawingOverlay } from './components/DrawingOverlay';

function App() {
  const {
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
    speedTier,
    setSpeedTier,
    cameraTiltDirection,
    setCameraTiltDirection,
  } = useControls();

  return (
    <div className="relative w-screen h-screen bg-black">
      <VideoFeed src="http://localhost:8000/mjpeg" />
      <DrawingOverlay />
      <ControlsOverlay
        axes={axes}
        droneType={droneType}
        commandCapabilities={commandCapabilities}
        speedTier={speedTier}
        cameraTiltDirection={cameraTiltDirection}
        onTakeoff={takeOff}
        onLand={land}
        onEstop={emergencyStop}
        onCalibrate={calibrate}
        onSpeedChange={setSpeedTier}
        onCameraTiltChange={setCameraTiltDirection}
      />
      <ControlSchemeToggle mode={mode} setMode={setMode} gamepadConnected={gamepadConnected} />
      <PluginControls />
    </div>
  );
}

export default App;
