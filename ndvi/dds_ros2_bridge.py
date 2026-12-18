#!/usr/bin/env python3
"""Ponte opcional ROS 2/DDS <-> AgroDT NDVI (sem alterar app.py).

Entrada: sensor_msgs/Image RED/NIR com mesmo header.stamp -> HTTP local AgroDT.
Saida: NDVI de capturas e ortomosaicos concluídos -> tópicos ROS 2.
O transporte entre nós ROS 2 é DDS via RMW. Não comanda robôs.
"""
from __future__ import annotations
import argparse
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlsplit

import numpy as np
from dds_contract import capture_id, capture_key, decode_ros_image, image_to_tiff, ndvi_to_ros_image, validate_flight_id


def processed_captures(root):
    db_path = Path(root) / "dados" / "capturas.sqlite3"
    if not db_path.is_file():
        return []
    try:
        with sqlite3.connect(db_path, timeout=2) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                """SELECT capture_id,flight_id,mean_ndvi,valid_pixels,width,height
                   FROM captures WHERE status='processed'
                   ORDER BY rowid DESC LIMIT 200""")]
    except sqlite3.Error:
        return []


def ready_mosaics(root):
    folder = Path(root) / "ortomosaicos"
    if not folder.is_dir():
        return []
    result = []
    for file in folder.glob("*/ndvi_ortomosaico.json"):
        try:
            item = json.loads(file.read_text(encoding="utf-8"))
            if item.get("status") == "ready":
                result.append((file.parent.name, item, file.parent / "ndvi_ortomosaico.tif"))
        except (OSError, ValueError):
            continue
    return result


def run():
    parser = argparse.ArgumentParser(description="Ponte ROS 2/DDS opcional para AgroDT NDVI")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent / "armazenamento")
    parser.add_argument("--flight-id", default="dds_drone_01")
    parser.add_argument("--api-url", default="http://127.0.0.1:8765")
    parser.add_argument("--red-topic", default="/agrodt/drone/camera/red")
    parser.add_argument("--nir-topic", default="/agrodt/drone/camera/nir")
    parser.add_argument("--max-map-mib", type=float, default=8.0)
    parser.add_argument("--publish-only", action="store_true", help="Apenas publicacao DDS; nao recebe imagens")
    args = parser.parse_args()
    validate_flight_id(args.flight_id)
    if args.max_map_mib <= 0:
        parser.error("--max-map-mib deve ser positivo")
    try:
        endpoint = urlsplit(args.api_url)
        if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1"
                or not endpoint.port or endpoint.username or endpoint.password
                or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment):
            raise ValueError()
    except ValueError:
        parser.error("Por seguranca, --api-url deve ser http://127.0.0.1:PORTA")
    api_key = os.environ.get("AGRODT_API_KEY", "")
    if not args.publish_only and not api_key:
        parser.error("Configure AGRODT_API_KEY para habilitar recebimento de imagens DDS")

    try:
        import rclpy
        from rclpy.node import Node
        from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy, qos_profile_sensor_data
        from sensor_msgs.msg import Image as RosImage
        from std_msgs.msg import String, Float32
    except ImportError as exc:
        parser.error("ROS 2 Jazzy/rclpy nao encontrado. Execute: source /opt/ros/jazzy/setup.bash (" + str(exc) + ")")

    rclpy.init()
    class NDVIDDSBridge(Node):
        def __init__(self):
            super().__init__("agrodt_ndvi_dds_bridge")
            self.root = args.root.resolve()
            self.received = {}
            self.published = set()
            self.published_mosaics = set()
            self.lock = threading.Lock()
            self.upload_lock = threading.Lock()
            self.max_map_bytes = int(args.max_map_mib * 1024 * 1024)
            reliable = QoSProfile(history=HistoryPolicy.KEEP_LAST, depth=10,
                                  reliability=ReliabilityPolicy.RELIABLE,
                                  durability=DurabilityPolicy.TRANSIENT_LOCAL)
            self.capture_summary_pub = self.create_publisher(String, "/agrodt/ndvi/captures/summary", reliable)
            self.capture_mean_pub = self.create_publisher(Float32, "/agrodt/ndvi/captures/mean", reliable)
            self.capture_map_pub = self.create_publisher(RosImage, "/agrodt/ndvi/captures/map", qos_profile_sensor_data)
            self.mosaic_summary_pub = self.create_publisher(String, "/agrodt/ndvi/mosaics/summary", reliable)
            self.mosaic_map_pub = self.create_publisher(RosImage, "/agrodt/ndvi/mosaics/map", qos_profile_sensor_data)
            if not args.publish_only:
                self.create_subscription(RosImage, args.red_topic,
                                         lambda msg: self.on_band("red", msg), qos_profile_sensor_data)
                self.create_subscription(RosImage, args.nir_topic,
                                         lambda msg: self.on_band("nir", msg), qos_profile_sensor_data)
            self.create_timer(2.0, self.publish_ready)
            self.get_logger().info(f"DDS ativo: ROOT={self.root}; ROS_DOMAIN_ID={os.environ.get('ROS_DOMAIN_ID','0')}")

        def on_band(self, band, msg):
            try:
                stamp = capture_key(msg)
                # Valida tipos e metadados antes de manter imagens na memoria.
                if msg.encoding not in ("mono8", "mono16", "16UC1", "32FC1"):
                    raise ValueError("Banda precisa ser imagem monocromatica")
                now = time.monotonic()
                with self.lock:
                    for key in list(self.received):
                        if now - self.received[key]["at"] > 30:
                            del self.received[key]
                    entry = self.received.setdefault(stamp, {"at": now})
                    entry[band] = msg
                    if "red" in entry and "nir" in entry:
                        pair = (entry["red"], entry["nir"])
                        del self.received[stamp]
                    else:
                        pair = None
                if pair:
                    if not self.upload_lock.acquire(blocking=False):
                        self.get_logger().warning("Upload anterior ativo; par descartado para evitar sobrecarga")
                        return
                    threading.Thread(target=self.upload_pair, args=(stamp, pair),
                                     daemon=True, name="dds-ndvi-upload").start()
            except (ValueError, TypeError) as exc:
                self.get_logger().warning(str(exc))

        def upload_pair(self, stamp, pair):
            try:
                import requests
                red, nir = (decode_ros_image(msg) for msg in pair)
                if red.shape != nir.shape:
                    raise ValueError("Bandas RED/NIR precisam ter mesma dimensao; alinhamento deve ser verificado")
                ident = capture_id(stamp)
                files = {
                    "red": (ident + "_red.tif", BytesIO(image_to_tiff(red)), "image/tiff"),
                    "nir": (ident + "_nir.tif", BytesIO(image_to_tiff(nir)), "image/tiff"),
                }
                response = requests.post(args.api_url.rstrip("/") + "/api/v1/captures",
                    data={"capture_id": ident, "flight_id": args.flight_id},
                    files=files, headers={"X-API-Key": api_key}, timeout=(10, 180))
                if response.status_code != 201:
                    self.get_logger().error(f"AgroDT recusou {ident}: HTTP {response.status_code}: {response.text[:160]}")
                else:
                    self.get_logger().info(f"Par DDS processado: {ident}")
            except Exception as exc:
                self.get_logger().error(f"Falha no par DDS: {str(exc)[:200]}")
            finally:
                self.upload_lock.release()

        def publish_map(self, publisher, values, stamp, frame_id=""):
            fields = ndvi_to_ros_image(values, stamp, frame_id)
            msg = RosImage()
            msg.header.stamp = fields["stamp"]
            msg.header.frame_id = fields["frame_id"]
            msg.height, msg.width = fields["height"], fields["width"]
            msg.encoding, msg.is_bigendian, msg.step = (
                fields["encoding"], fields["is_bigendian"], fields["step"])
            msg.data = fields["data"]
            publisher.publish(msg)

        def publish_ready(self):
            for item in processed_captures(self.root):
                key = (item["flight_id"], item["capture_id"])
                if key in self.published:
                    continue
                path = self.root / "analisadas" / key[0] / key[1] / "ndvi_valores.npy"
                if not path.is_file():
                    continue
                try:
                    values = np.load(path, allow_pickle=False, mmap_mode="r")
                    map_sent = values.ndim == 2 and values.nbytes <= self.max_map_bytes
                    publish_stamp = self.get_clock().now().to_msg()
                    if map_sent:
                        self.publish_map(self.capture_map_pub, values, publish_stamp)
                    meta = {"schema_version": 1, "kind": "capture", "flight_id": key[0],
                            "published_stamp": {"sec": publish_stamp.sec,
                                                "nanosec": publish_stamp.nanosec},
                            "capture_id": key[1], "mean_ndvi": item["mean_ndvi"],
                            "valid_pixels": item["valid_pixels"], "width": item["width"],
                            "height": item["height"], "map_published": map_sent,
                            "map_encoding": "32FC1", "georeferenced": False,
                            "note": "NDVI bruto. Alinhamento radiometrico/geografico nao validado."}
                    self.capture_summary_pub.publish(String(data=json.dumps(meta, ensure_ascii=False)))
                    self.capture_mean_pub.publish(Float32(data=float(item["mean_ndvi"])))
                    self.published.add(key)
                except (OSError, ValueError, TypeError) as exc:
                    self.get_logger().warning(f"Falha publicando captura {key[1]}: {exc}")

            for flight, report, geotiff in ready_mosaics(self.root):
                unique = (flight, report.get("created_at"))
                if unique in self.published_mosaics:
                    continue
                meta = {"schema_version": 1, "kind": "orthomosaic", "flight_id": flight,
                        "mean_ndvi": report.get("mean_ndvi"), "valid_pixels": report.get("valid_pixels"),
                        "width": report.get("width"), "height": report.get("height"),
                        "red_band": report.get("red_band"), "nir_band": report.get("nir_band"),
                        "map_published": False}
                publish_stamp = self.get_clock().now().to_msg()
                meta["published_stamp"] = {"sec": publish_stamp.sec,
                                           "nanosec": publish_stamp.nanosec}
                if geotiff.is_file():
                    try:
                        import rasterio
                        with rasterio.open(geotiff) as src:
                            meta["crs"] = src.crs.to_string() if src.crs else None
                            meta["transform"] = list(src.transform)[:6]
                            meta["nodata"] = src.nodata
                            if src.width * src.height * 4 <= self.max_map_bytes:
                                values = src.read(1, masked=True).filled(np.nan)
                                self.publish_map(self.mosaic_map_pub, values, publish_stamp)
                                meta["map_published"] = True
                    except (ImportError, ValueError, OSError, RuntimeError) as exc:
                        self.get_logger().warning(f"Mapa georreferenciado nao enviado: {exc}")
                self.mosaic_summary_pub.publish(String(data=json.dumps(meta, ensure_ascii=False)))
                self.published_mosaics.add(unique)

    node = NDVIDDSBridge()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    run()
