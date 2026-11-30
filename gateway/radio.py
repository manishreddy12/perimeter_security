"""Encode and verify compact simulated ABP uplinks carried by Webots radio packets."""

# JSON is used for camera results; struct/os implement the frame layout and launcher-provided keys.
import json
import os
import struct
from hmac import compare_digest

# Cryptography supplies AES payload encryption and CMAC integrity checks for each frame.
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.cmac import CMAC

# Default Edge-1 device address and the fixed simulated LoRaWAN application port.
DEFAULT_DEVICE = "da1b0126"
PORT = 1
# A 64-byte radio packet leaves 43 bytes for application data after local headers and MIC.
CHUNK_SIZE = 43
# Defensive limits for fragmentation and frame-counter jumps accepted by the decoder.
MAX_PARTS = 256
MAX_COUNTER_GAP = 16384


def session_key(name):
    """Read one hexadecimal session key inherited from the launcher environment."""
    return bytes.fromhex(os.environ[name])


def crypt_payload(key, device, counter, payload):
    """XOR payload bytes with the local LoRaWAN-style AES keystream for one frame counter."""
    # Build enough 16-byte counter blocks to cover every payload byte.
    blocks = b"".join(
        b"\x01" + bytes(5) + device + struct.pack("<I", counter) + bytes((0, block))
        for block in range(1, (len(payload) + 15) // 16 + 1)
    )
    # ECB is used only to generate AES counter blocks; the result is used as a keystream.
    cipher = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    stream = cipher.update(blocks) + cipher.finalize()
    return bytes(value ^ mask for value, mask in zip(payload, stream))


def mic(key, device, counter, message):
    """Return the four-byte AES-CMAC integrity code for one uplink frame."""
    cmac = CMAC(algorithms.AES(key))
    cmac.update(
        b"\x49" + bytes(5) + device + struct.pack("<I", counter)
        + bytes((0, len(message))) + message
    )
    return cmac.finalize()[:4]


class UplinkEncoder:
    """Fragment and encrypt an edge result for simulated Webots radio transport."""
    def __init__(
        self,
        device_hex=DEFAULT_DEVICE,
        network_key_name="PERIMETER_NWK_SKEY",
        app_key_name="PERIMETER_APP_SKEY",
    ):
        # Wire-format device ID, fixed frame header, independent session keys, and next frame counter.
        self.device = bytes.fromhex(device_hex)
        self.header = b"\x40" + self.device + b"\x00"
        self.network_key = session_key(network_key_name)
        self.app_key = session_key(app_key_name)
        self.counter = 0

    def encode(self, result):
        """Serialize a JSON-compatible result then pass its bytes to the common encoder."""
        payload = json.dumps(result, separators=(",", ":"), ensure_ascii=True).encode()
        return self.encode_bytes(payload)

    def encode_bytes(self, payload):
        """Yield one encrypted/MIC-protected radio frame per application fragment."""
        parts = [payload[i:i + CHUNK_SIZE] for i in range(0, len(payload), CHUNK_SIZE)]
        if len(parts) > MAX_PARTS:
            raise ValueError("Edge result exceeds the local uplink limit")
        # The first counter lets the decoder reject mixed fragments from different events.
        first_counter = self.counter
        for index, part in enumerate(parts):
            counter = self.counter
            self.counter += 1
            # Local header: first counter, zero-based part index, and total number of parts.
            fragment = struct.pack("<IHH", first_counter, index, len(parts)) + part
            message = self.header + struct.pack("<HB", counter & 0xffff, PORT)
            message += crypt_payload(self.app_key, self.device, counter, fragment)
            yield message + mic(self.network_key, self.device, counter, message)


class UplinkDecoder:
    """Verify, decrypt, order, and reassemble simulated uplink frames for one device."""
    def __init__(
        self,
        device_hex=DEFAULT_DEVICE,
        network_key_name="PERIMETER_NWK_SKEY",
        app_key_name="PERIMETER_APP_SKEY",
        json_payload=True,
    ):
        self.device = bytes.fromhex(device_hex)
        self.header = b"\x40" + self.device + b"\x00"
        self.network_key = session_key(network_key_name)
        self.app_key = session_key(app_key_name)
        self.json_payload = json_payload
        # Last accepted full counter plus current event reassembly state.
        self.counter = -1
        self.first = None
        self.parts = []

    def decode(self, frame):
        """Return a complete decoded event only after the final valid fragment arrives."""
        # Reject the wrong device/port or packets outside the expected simulated frame size.
        if not 22 <= len(frame) <= 64 or frame[:6] != self.header or frame[8] != PORT:
            return None
        # Frames carry only 16 counter bits; rebuild the monotonic full counter locally.
        low_counter = struct.unpack_from("<H", frame, 6)[0]
        counter = (max(self.counter, 0) & ~0xffff) | low_counter
        if counter <= self.counter:
            counter += 0x10000
        if counter - self.counter > MAX_COUNTER_GAP:
            return None
        # Verify integrity before decrypting/using a frame.
        if not compare_digest(frame[-4:], mic(self.network_key, self.device, counter, frame[:-4])):
            return None
        self.counter = counter
        fragment = crypt_payload(self.app_key, self.device, counter, frame[9:-4])
        # Read and validate the local fragmentation header after decryption.
        first, index, total = struct.unpack_from("<IHH", fragment)
        if not 0 <= index < total <= MAX_PARTS or first + index != counter:
            return None
        if index == 0:
            self.first = first
            self.parts = []
        if self.first != first or index != len(self.parts):
            return None
        self.parts.append(fragment[8:])
        if len(self.parts) == total:
            payload = b"".join(self.parts)
            self.parts = []
            self.first = None
            # Camera data is JSON; vibration keeps its compact binary payload for a later codec.
            return json.loads(payload) if self.json_payload else payload
        return None
