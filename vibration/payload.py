"""Pack vibration results and optional pair IDs into the compact radio payload."""



from __future__ import annotations

# struct defines the fixed binary layout; uuid and datetime encode event identity and time compactly.
import struct
import uuid
from datetime import datetime, timezone

# Shared metadata is restored after decoding because these values are not repeated over radio.
from config import PERIMETER_ZONE, VIBRATION_EDGE_ID, VIBRATION_EDGE_PROFILE
from vibration.model import CLASS_NAMES, SAMPLE_RATE_HZ, WINDOW_SIZE, TinyVibrationCNN, parameter_count


# Correlation UUID plus event UUID, timestamp, class, confidence, RMS, peak, and latency.
# A zero UUID means this ordinary vibration window is not part of a paired scenario.
PAYLOAD_FORMAT = "<16s16sIBHHHH"
# Fixed 45-byte result; the simulated radio encoder fragments it across two frames.
PAYLOAD_SIZE = struct.calcsize(PAYLOAD_FORMAT)
# Static model metadata recovered after decoding rather than sent in every uplink.
MODEL_PARAMETERS = parameter_count(TinyVibrationCNN())


def encode_vibration_event(event: dict[str, object]) -> bytes:
    """Pack a result into the fixed 45-byte payload, using zero UUID when unpaired."""
    return struct.pack(
        PAYLOAD_FORMAT,
        # Correlation ID links a staged camera scenario; zero marks an unpaired window.
        uuid.UUID(str(event["correlation_id"])).bytes if event.get("correlation_id") else bytes(16),
        # The event UUID and UTC seconds identify this specific sensor window.
        uuid.UUID(str(event["event_id"])).bytes,
        int(datetime.fromisoformat(str(event["timestamp"])).timestamp()),
        # A one-byte class index plus fixed-point values avoid costly JSON over the radio link.
        CLASS_NAMES.index(str(event["classification"])),
        round(float(event["confidence"]) * 10_000),
        round(float(event["rms_g"]) * 10_000),
        round(float(event["peak_g"]) * 10_000),
        # Microseconds are capped at the maximum unsigned 16-bit integer.
        min(65_535, round(float(event["latency_ms"]) * 1_000)),
    )


def decode_vibration_event(payload: bytes) -> dict[str, object]:
    """Validate and expand the compact payload into the cloud application's event schema."""
    if len(payload) != PAYLOAD_SIZE:
        raise ValueError(f"Unexpected vibration payload size: {len(payload)}")
    correlation_id, event_id, timestamp, class_index, confidence, rms, peak, latency = struct.unpack(
        PAYLOAD_FORMAT, payload
    )
    # Add fixed device, model, profile, and zone configuration not repeated in the radio payload.
    return {
        "event_type": "vibration",
        "event_id": str(uuid.UUID(bytes=event_id)),
        "correlation_id": str(uuid.UUID(bytes=correlation_id)) if any(correlation_id) else None,
        "timestamp": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
        "edge_id": VIBRATION_EDGE_ID,
        "zone": PERIMETER_ZONE,
        "classification": CLASS_NAMES[class_index],
        "confidence": confidence / 10_000.0,
        "rms_g": rms / 10_000.0,
        "peak_g": peak / 10_000.0,
        "latency_ms": latency / 1_000.0,
        "model": "Tiny 1D CNN",
        "model_parameters": MODEL_PARAMETERS,
        "sample_rate_hz": SAMPLE_RATE_HZ,
        "window_samples": WINDOW_SIZE,
        "resource_profile": VIBRATION_EDGE_PROFILE,
    }
