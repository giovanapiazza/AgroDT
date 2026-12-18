"""Contrato de imagens para a ponte ROS 2/DDS AgroDT.

Sem imports ROS 2: valida sensores em testes unitários e converte bandas
monocromáticas ROS Image para TIFF sem alterar seus valores.
"""
from __future__ import annotations
from io import BytesIO
import re

import numpy as np
from PIL import Image

SUPPORTED_ENCODINGS = {"mono8": "u1", "mono16": "u2", "16UC1": "u2", "32FC1": "f4"}
SAFE_FLIGHT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_flight_id(flight_id):
    if not SAFE_FLIGHT.fullmatch(flight_id or ""):
        raise ValueError("flight_id deve ter 1-64 caracteres alfanumericos, '-' ou '_'")
    return flight_id


def capture_key(message):
    """Usa o timestamp da captura, nunca o instante de recebimento na rede."""
    stamp = message.header.stamp
    sec, nanosec = int(stamp.sec), int(stamp.nanosec)
    if sec < 0 or not (0 <= nanosec < 1_000_000_000) or (sec == 0 and nanosec == 0):
        raise ValueError("RED e NIR precisam ter header.stamp valido e sincronizado")
    return (sec, nanosec)


def capture_id(stamp):
    sec, nanosec = stamp
    return f"dds_{sec}_{nanosec:09d}"


def decode_ros_image(message):
    """Decodifica sensor_msgs/Image mono8, mono16, 16UC1 ou 32FC1, com stride e endianness."""
    encoding = str(message.encoding)
    if encoding not in SUPPORTED_ENCODINGS:
        raise ValueError(f"Encoding nao suportado: {encoding}; use mono8, mono16, 16UC1 ou 32FC1")
    width, height, step = int(message.width), int(message.height), int(message.step)
    if width <= 0 or height <= 0 or width * height > 8_000_000:
        raise ValueError("Imagem vazia ou com mais de 8 milhoes de pixels")
    dtype = np.dtype(SUPPORTED_ENCODINGS[encoding])
    if dtype.itemsize > 1:
        dtype = dtype.newbyteorder(">" if message.is_bigendian else "<")
    if step < width * dtype.itemsize or step % dtype.itemsize:
        raise ValueError("step invalido para largura e encoding")
    raw = memoryview(message.data)
    if len(raw) != step * height:
        raise ValueError("Payload Image diferente de step * height")
    values = np.ndarray((height, width), dtype=dtype, buffer=raw, strides=(step, dtype.itemsize))
    # Valor físico intacto: apenas normaliza representação nativa da máquina.
    return np.ascontiguousarray(values, dtype=dtype.newbyteorder("="))


def image_to_tiff(values):
    if values.ndim != 2 or values.dtype not in (np.dtype("uint8"), np.dtype("uint16"), np.dtype("float32")):
        raise ValueError("Imagem precisa ser monocromatica uint8, uint16 ou float32")
    target = BytesIO()
    Image.fromarray(values).save(target, format="TIFF")
    return target.getvalue()


def ndvi_to_ros_image(values, stamp, frame_id=""):
    """Cria o payload dos campos ROS Image sem depender de rclpy."""
    array = np.asarray(values, dtype="<f4")
    if array.ndim != 2 or not array.size:
        raise ValueError("Mapa NDVI precisa ser matriz 2D")
    return {
        "height": int(array.shape[0]),
        "width": int(array.shape[1]),
        "encoding": "32FC1",
        "is_bigendian": 0,
        "step": int(array.shape[1] * 4),
        "data": np.ascontiguousarray(array).tobytes(),
        "frame_id": frame_id,
        "stamp": stamp,
    }
