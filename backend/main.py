#!/usr/bin/env python3
import logging
import os

from utils.logging_config import bootstrap_runtime, configure_logging

bootstrap_runtime()

import argparse
import threading
import queue
import signal
import sys

from models.s2x_rc import S2xDroneModel
from protocols.s2x_rc_protocol_adapter import S2xRCProtocolAdapter
from protocols.s2x_video_protocol import S2xVideoProtocolAdapter

from models.wifi_uav_rc import WifiUavRcModel
from protocols.wifi_uav_rc_protocol_adapter import WifiUavRcProtocolAdapter
from protocols.wifi_uav_video_protocol import WifiUavVideoProtocolAdapter

from models.cooingdv_rc import CooingdvRcModel
from protocols.cooingdv_rc_protocol_adapter import CooingdvRcProtocolAdapter
from protocols.cooingdv_jieli_rc_protocol_adapter import CooingdvJieliRcProtocolAdapter
from protocols.cooingdv_jieli_video_protocol import CooingdvJieliVideoProtocolAdapter
from protocols.cooingdv_video_protocol import CooingdvVideoProtocolAdapter
from models.wifi_cam_rc import WifiCamRcModel
from protocols.wifi_cam_rc_protocol_adapter import WifiCamRcProtocolAdapter
from protocols.wifi_cam_video_protocol import WifiCamVideoProtocolAdapter
from models.x69_lg_rc import X69LgRcModel
from protocols.x69_lg_rc_protocol_adapter import X69LgRcProtocolAdapter
from protocols.x69_lg_video_protocol import X69LgVideoProtocolAdapter
from protocols.x69_lg_rtsp_video_protocol import X69LgRtspVideoProtocolAdapter
from protocols.x69_lg_jpeg_video_protocol import X69LgJpegVideoProtocolAdapter
from protocols.x69_lg_video_mode import normalize_x69_video_mode
from models.xr872_rc import XR872RcModel
from protocols.xr872_rc_protocol_adapter import XR872RcProtocolAdapter
from protocols.xr872_video_protocol import XR872VideoProtocolAdapter
from models.fh_rc import FhRcModel
from protocols.fh_rc_protocol_adapter import FhRcProtocolAdapter
from protocols.fh_video_protocol import FhVideoProtocolAdapter

from services.flight_controller import FlightController
from services.video_receiver import VideoReceiverService
from utils.wifi_uav_variants import WIFI_UAV_DRONE_TYPES, resolve_wifi_uav_variant
from views.cli_rc import CLIView
from views.opencv_video_view import OpenCVVideoView

COOINGDV_DRONE_TYPES = {"cooingdv", "cooingdv_jieli"}


configure_logging()
logger = logging.getLogger(__name__)

def main():
    parser = argparse.ArgumentParser(description="Drone teleoperation interface")
    parser.add_argument("--drone-type", type=str, default="s2x",
                        choices=["s2x", "wifi_uav", "wifi_uav_fld", "wifi_uav_uav", "cooingdv", "cooingdv_jieli", "wifi_cam", "x69_lg", "xr872", "fh"],
                        help="Type of drone to control (s2x, wifi_uav, wifi_uav_fld, wifi_uav_uav, cooingdv, cooingdv_jieli, wifi_cam, x69_lg, xr872, or fh, default: s2x)")
    parser.add_argument("--drone-ip", type=str,
                        help="Drone UDP IP address (default: s2x=172.16.10.1, wifi_uav=192.168.169.1, cooingdv=192.168.1.1, wifi_cam=192.168.4.153, x69_lg=172.16.11.1)")
    parser.add_argument("--control-port", type=int,
                        help="Drone control port (default: s2x=8080, wifi_uav=8800)")
    parser.add_argument("--video-port", type=int,
                        help="Drone video port (default: s2x=8888, wifi_uav=8800)")
    parser.add_argument("--rate", type=float, default=None,
                        help="Control packets per second (default depends on drone type)")
    parser.add_argument("--with-video", action="store_true",
                        help="Enable video feed")
    parser.add_argument("--dump-frames", action="store_true",
                        help="Dump video frames to files")
    parser.add_argument("--dump-packets", action="store_true",
                        help="Dump raw video packets to files")
    args = parser.parse_args()

    # Create model, protocol adapter, and controller
    if args.drone_type == "s2x":
        logger.info("[main] Using S2X drone implementation.")
        default_ip = "172.16.10.1"
        default_control_port = 8080
        default_video_port = 8888
        default_rate = 80.0
        
        drone_ip = args.drone_ip if args.drone_ip else default_ip
        control_port = args.control_port if args.control_port else default_control_port
        video_port = args.video_port if args.video_port else default_video_port

        drone_model = S2xDroneModel()
        protocol_adapter = S2xRCProtocolAdapter(drone_ip, control_port)
        video_protocol_adapter_class = S2xVideoProtocolAdapter
    elif args.drone_type in WIFI_UAV_DRONE_TYPES:
        wifi_uav_variant = resolve_wifi_uav_variant(args.drone_type)
        logger.info("[main] Using WiFi UAV drone implementation (variant=%s).", wifi_uav_variant)
        default_ip = "192.168.169.1"
        default_control_port = 8800
        default_video_port = 8800 # For WifiUAV, control and video often use the same port
        default_rate = 80.0

        drone_ip = args.drone_ip if args.drone_ip else default_ip
        control_port = args.control_port if args.control_port else default_control_port
        video_port = args.video_port if args.video_port else default_video_port

        drone_model = WifiUavRcModel()
        protocol_adapter = WifiUavRcProtocolAdapter(drone_ip, control_port, variant=wifi_uav_variant)
        video_protocol_adapter_class = WifiUavVideoProtocolAdapter
    elif args.drone_type in COOINGDV_DRONE_TYPES:
        logger.info("[main] Using Cooingdv drone implementation (%s).", args.drone_type)
        if args.drone_type == "cooingdv_jieli":
            default_ip = "192.168.8.15"
            default_control_port = 2228
            default_video_port = 0
        else:
            default_ip = "192.168.1.1"
            default_control_port = 7099
            default_video_port = 7070  # RTSP port for video streaming
        default_rate = 20.0

        drone_ip = args.drone_ip if args.drone_ip else default_ip
        control_port = args.control_port if args.control_port else default_control_port
        video_port = args.video_port if args.video_port else default_video_port

        drone_model = CooingdvRcModel()
        if args.drone_type == "cooingdv_jieli":
            protocol_adapter = CooingdvJieliRcProtocolAdapter(drone_ip, control_port)
            video_protocol_adapter_class = CooingdvJieliVideoProtocolAdapter
        else:
            protocol_adapter = CooingdvRcProtocolAdapter(drone_ip, control_port)
            video_protocol_adapter_class = CooingdvVideoProtocolAdapter
    elif args.drone_type == "wifi_cam":
        logger.info("[main] Using WiFi_CAM native UDP implementation.")
        default_ip = "192.168.4.153"
        default_control_port = 8090
        default_video_port = 8080
        default_rate = 25.0

        drone_ip = args.drone_ip if args.drone_ip else default_ip
        control_port = args.control_port if args.control_port else default_control_port
        video_port = args.video_port if args.video_port else default_video_port

        drone_model = WifiCamRcModel()
        protocol_adapter = WifiCamRcProtocolAdapter(
            drone_ip,
            control_port,
            command_mode=os.getenv("WIFI_CAM_COMMAND_MODE", "auto"),
        )
        video_protocol_adapter_class = WifiCamVideoProtocolAdapter
    elif args.drone_type == "x69_lg":
        x69_video_mode = normalize_x69_video_mode(os.getenv("X69_LG_VIDEO_MODE"))
        default_ip = "172.16.11.1"
        default_control_port = 23458
        default_rate = 25.0

        drone_ip = args.drone_ip if args.drone_ip else default_ip
        control_port = args.control_port if args.control_port else default_control_port

        drone_model = X69LgRcModel()
        protocol_adapter = X69LgRcProtocolAdapter(
            drone_ip,
            control_port,
            local_port=int(os.getenv("X69_LG_LOCAL_CONTROL_PORT", 0)),
        )
        x69_debug = os.getenv("X69_LG_VIDEO_DEBUG", "false").lower() in ("1", "true", "yes", "on")

        if x69_video_mode == "jpeg":
            logger.info("[main] Using X69/LG JPEG video (legacy UDP 7070/7080).")
            video_port = args.video_port if args.video_port else int(
                os.getenv("X69_LG_JPEG_LOCAL_PORT", os.getenv("VIDEO_PORT", 7070))
            )
            video_protocol_adapter_class = X69LgJpegVideoProtocolAdapter
        elif x69_video_mode == "rtsp":
            logger.info("[main] Using X69/LG RTSP video.")
            default_video_port = 554
            video_port = args.video_port if args.video_port else int(
                os.getenv("VIDEO_PORT", os.getenv("X69_LG_RTSP_PORT", default_video_port))
            )
            video_protocol_adapter_class = X69LgRtspVideoProtocolAdapter
        else:
            logger.info("[main] Using X69/LG H.265 video (UDP port 1234).")
            default_video_port = 1234
            video_port = args.video_port if args.video_port else default_video_port
            video_protocol_adapter_class = X69LgVideoProtocolAdapter
    elif args.drone_type == "xr872":
        logger.info("[main] Using XR872 UDP RC and JPEG video implementation.")
        drone_ip = args.drone_ip or "192.168.28.1"
        control_port = args.control_port if args.control_port is not None else 7080
        video_port = args.video_port if args.video_port is not None else 7070
        default_rate = 1000.0 / 140.0
        drone_model = XR872RcModel()
        protocol_adapter = XR872RcProtocolAdapter(drone_ip, control_port)
        video_protocol_adapter_class = XR872VideoProtocolAdapter
    elif args.drone_type == "fh":
        logger.info("[main] Using FH TCP camera and serial-over-UDP controller implementation.")
        drone_ip = args.drone_ip or os.getenv("DRONE_IP", "172.19.10.1")
        control_port = args.control_port if args.control_port is not None else int(os.getenv("CONTROL_PORT", 8866))
        video_port = args.video_port if args.video_port is not None else 0
        default_rate = 70.0
        drone_model = FhRcModel()
        protocol_adapter = FhRcProtocolAdapter()
        video_protocol_adapter_class = FhVideoProtocolAdapter
    else:
        # Should not happen due to choices in argparse
        logger.error("[main] Unknown drone type: %s", args.drone_type)
        sys.exit(1)

    control_rate = args.rate if args.rate is not None else default_rate
    controller = FlightController(drone_model, protocol_adapter, control_rate)
    

    
    # Start video if requested
    video_view = None
    video_receiver = None
    video_thread = None
    
    if args.with_video:
        # Define the blueprint for the video protocol adapter.
        # The VideoReceiverService will create and manage the instance.
        if args.drone_type == "s2x":
            video_protocol_args = {
                "drone_ip": drone_ip,
                "control_port": control_port,
                "video_port": video_port
            }
        elif args.drone_type in WIFI_UAV_DRONE_TYPES:
            video_protocol_args = {
                "drone_ip": drone_ip,
                "control_port": control_port,
                "video_port": video_port,
                "variant": wifi_uav_variant,
                "debug": os.getenv("WIFI_UAV_VIDEO_DEBUG", "false").lower() in ("1", "true", "yes", "on"),
            }
        elif args.drone_type in COOINGDV_DRONE_TYPES:
            video_protocol_args = {
                "drone_ip": drone_ip,
                "control_port": control_port,
                "video_port": video_port
            }
            if args.drone_type == "cooingdv_jieli":
                video_protocol_args["video_port"] = video_port or 6666
        elif args.drone_type == "wifi_cam":
            video_protocol_args = {
                "drone_ip": drone_ip,
                "control_port": control_port,
                "video_port": video_port,
            }
        elif args.drone_type == "x69_lg":
            if x69_video_mode == "jpeg":
                video_protocol_args = {
                    "drone_ip": drone_ip,
                    "control_port": int(os.getenv("X69_LG_JPEG_CMD_PORT", 7080)),
                    "video_port": video_port,
                    "local_port": int(os.getenv("X69_LG_JPEG_LOCAL_PORT", 7070)),
                    "cmd_port": int(os.getenv("X69_LG_JPEG_CMD_PORT", 7080)),
                    "decrypt_packets": os.getenv("X69_LG_JPEG_DECRYPT", "true").lower()
                    in ("1", "true", "yes", "on"),
                    "stop_h265_first": os.getenv("X69_LG_JPEG_STOP_H265", "true").lower()
                    in ("1", "true", "yes", "on"),
                    "debug": x69_debug,
                }
            elif x69_video_mode == "rtsp":
                video_protocol_args = {
                    "drone_ip": drone_ip,
                    "control_port": int(os.getenv("X69_LG_VIDEO_CONTROL_PORT", 23459)),
                    "video_port": video_port,
                    "rtsp_path": os.getenv("X69_LG_RTSP_PATH", "/live/ch00_1"),
                    "rtsp_url": os.getenv("X69_LG_RTSP_URL", "").strip() or None,
                    "jpeg_quality": int(os.getenv("X69_LG_RTSP_JPEG_QUALITY", "85")),
                    "debug": x69_debug,
                }
            else:
                video_protocol_args = {
                    "drone_ip": drone_ip,
                    "control_port": int(os.getenv("X69_LG_VIDEO_CONTROL_PORT", 23459)),
                    "video_port": video_port,
                    "local_control_port": int(os.getenv("X69_LG_LOCAL_VIDEO_CONTROL_PORT", 23459)),
                    "jpeg_quality": int(os.getenv("X69_LG_JPEG_QUALITY", 12)),
                    "output_width": int(os.getenv("X69_LG_OUTPUT_WIDTH", 640)),
                    "output_fps": int(os.getenv("X69_LG_OUTPUT_FPS", 15)),
                    "debug": x69_debug,
                }
        elif args.drone_type == "xr872":
            video_protocol_args = {
                "drone_ip": drone_ip,
                "control_port": control_port,
                "video_port": video_port,
                "debug": os.getenv("XR872_VIDEO_DEBUG", "false").lower() in ("1", "true", "yes", "on"),
            }
        elif args.drone_type == "fh":
            video_protocol_args = {
                "drone_ip": drone_ip,
                "control_port": control_port,
                "username": os.getenv("FH_USERNAME", "guanxukeji"),
                "password": os.getenv("FH_PASSWORD", "gxrdw60"),
                "aes_key": os.getenv("FH_AES_KEY", "guanxukj@fh8620."),
                "encoder_id": int(os.getenv("FH_ENCODER_ID", 2)),
                "device_type": int(os.getenv("FH_DEVICE_TYPE", 9)),
                "transport_mode": int(os.getenv("FH_TRANSPORT_MODE", 0)),
                "timeout": float(os.getenv("FH_TIMEOUT", 5)),
                "stream_timeout": float(os.getenv("FH_STREAM_TIMEOUT", 15)),
                "ffmpeg": os.getenv("FFMPEG", "ffmpeg"),
            }
        
        frame_queue = queue.Queue(maxsize=100)
        video_receiver = VideoReceiverService(
            video_protocol_adapter_class, # The class to instantiate
            video_protocol_args,          # The arguments for it
            frame_queue,
            dump_frames=args.dump_frames,
            dump_packets=args.dump_packets,
            rc_adapter=protocol_adapter if args.drone_type in WIFI_UAV_DRONE_TYPES or args.drone_type in {"wifi_cam", "fh"} else None,
        )
        video_view = OpenCVVideoView(frame_queue)
        
        # Start video receiver service. It now handles the protocol's lifecycle.
        video_receiver.start()
        
        # Run HighGUI in its own, non-daemon thread
        video_thread = threading.Thread(
            target=video_view.run,
            name="OpenCVVideoThread"
        )
        video_thread.start()

    # Start controller
    controller.start()
    
    # Set up signal handler for clean shutdown
    def signal_handler(sig, frame):
        logger.info("[main] Caught signal, shutting down...")
        
        # First stop video components
        if video_receiver:
            video_receiver.stop()
        if video_view:
            video_view.stop()
        if video_thread:
            video_thread.join(timeout=1.0)
        
        # Then stop controller
        controller.stop()
        if hasattr(protocol_adapter, "stop"):
            protocol_adapter.stop()
        
        # Exit more forcefully, but only if threads haven't cleaned up
        if video_thread and video_thread.is_alive():
            logger.warning("[main] Forcing exit due to lingering threads")
            os._exit(0)
        else:
            # Normal exit
            sys.exit(0)
    
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    # Start CLI view
    try:
        view = CLIView(controller)
        view.run()
    except KeyboardInterrupt:
        pass
    finally:
        # Clean up in reverse order of creation
        controller.stop()
        if hasattr(protocol_adapter, "stop"):
            protocol_adapter.stop()
        
        # Clean up video components
        if video_view:
            video_view.stop()
        if video_receiver:
            video_receiver.stop()
        if video_thread:
            video_thread.join()          # wait until the window thread exits

if __name__ == "__main__":
    main()
