"""
🎵 Audio Controller v8 - AntiStall Edition
Fixed EQ (bass/mids/treble ab sach me kaam karte hain)
Vectorized DSP (koi per-sample Python loop nahi)
AntiStall watchdog - audio kabhi rukta nahi
"""
VERSION = "v8.2-stealth"
import numpy as np
import os
import re
import json
import logging
import asyncio
import warnings
import time

warnings.filterwarnings('ignore')

# Try to import scipy, fallback to basic processing if not available
try:
    from scipy import signal
    SCIPY_AVAILABLE = True
except ImportError:
    SCIPY_AVAILABLE = False
    print("⚠️ Scipy not available - basic audio processing only")

from pyrogram import Client, filters as pyro_filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from pyrogram.enums import ParseMode, ChatType
from pyrogram.errors import PeerIdInvalid

# Raw MTProto (mic ka muted flag set karne ke liye)
try:
    from pyrogram.raw import functions as raw_functions, types as raw_types
    RAW_OK = True
except ImportError:  # pragma: no cover
    raw_functions = raw_types = None
    RAW_OK = False

from pytgcalls import PyTgCalls, idle
from pytgcalls import filters as pytg_filters
from pytgcalls.types import (
    Device,
    Direction,
    ExternalMedia,
    MediaStream,
    RecordStream,
    StreamFrames
)
from pytgcalls.types.raw import AudioParameters
from pytgcalls.exceptions import NoActiveGroupCall


# ==================== CONFIGURATION ====================
API_ID = int(os.getenv("API_ID", "35614288"))
API_HASH = os.getenv("API_HASH", "8e4632a75a1500058a638b82b98947b5")
BOT_TOKEN = os.getenv("BOT_TOKEN", "9007133606:AAHLmbTofnOcT9W5-NBmFVPVnzmhOtcpE68")
OWNER_ID = int(os.getenv("OWNER_ID", "8700995792"))
STRING_SESSION = "BAJFTosAXnaShqyIaaQckj_6xGHZDoR7fjndYTsbL8IXkdNuCBvhXXxPur5YGQCSNQ8fCl3qXvTaxhEXoT0_rr13s0Efc85Rq3dPye_IQg5IWfby0XjGJ4eFxmM8OKk98gsBZhIIZVVHmFQGenh4Jv_BuoRvybVKcecbrhzdmFhs56KGFfU1lkMrhqZKyo5H1wGKW2QE6gtdh-MGpWg6yFZRc62cGKxi9zt2xZrwbx4XGLsfwQtYXEISR6MDX72OhXHG-fG7lSdx9hElHseXjSWbF4AeLrSIvPoZmi_2QCuhdclInylNS8DvMHpgBsIwFET9v42ZS2P3t3g8LukY_NYjPt9xvgAAAAIGnqjQAA"
STRING_SESSION = os.getenv("STRING_SESSION", STRING_SESSION)
RECORD_GROUP = int(os.getenv("RECORD_GROUP", "-1004445149396"))
# ======================================================

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Disable noisy logs
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("pytgcalls").setLevel(logging.WARNING)

# MAX BITRATE - 512kbps for CD quality
AUDIO_PARAMETERS = AudioParameters(bitrate=512000, channels=2)

# ==================== CLIENTS ====================
bot_app = Client("botn_v7", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)
user_app = Client("useron_v7", api_id=API_ID, api_hash=API_HASH, session_string=STRING_SESSION)
call_py = PyTgCalls(user_app)

# STATE
forward_chats = set()
is_muted = False
is_recording = False
RECORD_SOURCE = RECORD_GROUP
bot_start_time = time.time()

# USER MANAGEMENT
approved_users = set()

# ==================== AUDIO CONFIG - ENHANCED ====================
audio_config = {
    'volume': 100,
    'bass': 0,          # unlimited (lowshelf style)
    'mids': 0,          # 1kHz peaking (same as HTML amplifier)
    'treble': 0,        # unlimited (highshelf style)
    'gain': 0,
    'highpass': False,
    'lowpass': False,
    # UNLIMITED ECHO - no limits!
    'echo_delay': 70,          # ms (0-5000+)
    'echo_decay': 0.32,        # attenuation (0-5.0)
    'freq_shift': 0.0,         # hata diya - inaudible tha, har frame pe CPU kha raha tha
    'pre_gain': 1.0,           # input multiplier (0.1-10.0)
    # NEW: Overdrive / Distortion
    'overdrive': 0,            # 0-100
    'overdrive_gain': 1.0,     # 1.0-10.0
    'overdrive_tone': 0.5,     # 0.0-1.0
    # NEW: Reverb
    'reverb_room': 0,          # 0-100
    'reverb_damp': 0.5,        # 0.0-1.0
    # NEW: Stereo Width
    'stereo_width': 0,         # -100 to 100
}

# ==================== DYNAMIC CLIENTS ====================
dynamic_clients = {}
dynamic_clients_lock = asyncio.Lock()

# ==================== MULTI USERBOT SYSTEM (up to 5 extra) ====================
MAX_EXTRA_USERBOTS = 5
# slot -> {
#   "name": "userbot1",
#   "phone": "+91...",
#   "session_string": "...",
#   "user_app": Client,
#   "call_py": PyTgCalls,
#   "forward_chats": set(),
#   "is_active": True,
# }
extra_userbots = {}
extra_userbots_lock = asyncio.Lock()
selected_slots = set()          # which slots are currently selected for /join
pending_logins = {}             # owner_id -> login state dict
USERBOT_STATE_FILE = "userbots_state.json"

def save_userbots_state():
    try:
        data = {
            "selected_slots": sorted(selected_slots),
            "userbots": {}
        }
        for slot, ub in extra_userbots.items():
            data["userbots"][str(slot)] = {
                "name": ub.get("name", f"userbot{slot}"),
                "phone": ub.get("phone", ""),
                "session_string": ub.get("session_string", ""),
            }
        with open(USERBOT_STATE_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving userbots state: {e}")

def load_userbots_state():
    global selected_slots
    try:
        with open(USERBOT_STATE_FILE, "r") as f:
            data = json.load(f)
        selected_slots = set(data.get("selected_slots", []))
        return data.get("userbots", {})
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error(f"Error loading userbots state: {e}")
        return {}

async def start_extra_userbot(slot, session_string, name=None, phone=""):
    """Start an extra userbot from session string and register it"""
    async with extra_userbots_lock:
        if slot in extra_userbots:
            return False, "Slot already running"
        if len(extra_userbots) >= MAX_EXTRA_USERBOTS:
            return False, f"Max {MAX_EXTRA_USERBOTS} extra userbots allowed"

    try:
        ub_app = Client(
            f"extra_ub_{slot}",
            api_id=API_ID,
            api_hash=API_HASH,
            session_string=session_string
        )
        await ub_app.start()
        ub_call = PyTgCalls(ub_app)
        await ub_call.start()

        me = await ub_app.get_me()
        display_name = name or f"userbot{slot}"
        if me.first_name:
            display_name = me.first_name

        client_data = {
            "name": display_name,
            "phone": phone or (me.phone_number or ""),
            "session_string": session_string,
            "user_app": ub_app,
            "call_py": ub_call,
            "forward_chats": set(),
            "is_active": True,
            "user_id": me.id,
        }

        async with extra_userbots_lock:
            extra_userbots[slot] = client_data
            selected_slots.add(slot)

        save_userbots_state()
        logger.info(f"Extra userbot slot {slot} started: {display_name} ({me.id})")
        return True, display_name
    except Exception as e:
        logger.error(f"Failed to start extra userbot slot {slot}: {e}")
        return False, str(e)

async def stop_extra_userbot(slot):
    async with extra_userbots_lock:
        ub = extra_userbots.pop(slot, None)
        selected_slots.discard(slot)
    if ub is None:
        return False, "Slot not found"
    try:
        for chat in list(ub.get("forward_chats", set())):
            try:
                await ub["call_py"].leave_call(chat)
            except Exception:
                pass
        try:
            await ub["call_py"].stop()
        except Exception:
            pass
        try:
            await ub["user_app"].stop()
        except Exception:
            pass
        save_userbots_state()
        logger.info(f"Extra userbot slot {slot} stopped")
        return True, "Stopped"
    except Exception as e:
        return False, str(e)

def get_selected_userbots():
    """Return list of (slot, data) for currently selected & active userbots"""
    result = []
    for slot in sorted(selected_slots):
        ub = extra_userbots.get(slot)
        if ub and ub.get("is_active"):
            result.append((slot, ub))
    return result

# ==================== PERSISTENCE ====================
STATE_FILE = "bot_state.json"

def save_state():
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({
                "approved_users": sorted(approved_users),
                "audio_config": audio_config,
                "record_source": RECORD_SOURCE,
            }, f, indent=2)
        save_userbots_state()
    except Exception as e:
        logger.error(f"Error saving state: {e}")

def load_state():
    global RECORD_SOURCE
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
        approved_users.update(int(uid) for uid in data.get("approved_users", []))
        saved_config = data.get("audio_config")
        if isinstance(saved_config, dict):
            for k, v in saved_config.items():
                if k in audio_config:
                    audio_config[k] = v
        saved_source = data.get("record_source")
        if saved_source is not None:
            RECORD_SOURCE = saved_source
        logger.info(f"Loaded state: {len(approved_users)} approved user(s), source: {RECORD_SOURCE}")
    except FileNotFoundError:
        logger.info("No saved state found - starting fresh")
    except Exception as e:
        logger.error(f"Error loading state: {e}")

# ==================== AUTHORIZATION ====================

async def _authorized_filter(_, __, message):
    user_id = message.from_user.id if message.from_user else None
    if user_id == OWNER_ID or user_id in approved_users:
        return True
    logger.info(f"Unauthorized access from {user_id} - ignoring")
    return False

def authorized_only():
    return pyro_filters.create(_authorized_filter)

# ==================== UTILITY FUNCTIONS ====================

def escape_markdown(text):
    if not text:
        return ""
    specials = "`*_["
    return "".join("\\" + c if c in specials else c for c in text)

def get_uptime():
    uptime_seconds = int(time.time() - bot_start_time)
    days = uptime_seconds // 86400
    hours = (uptime_seconds % 86400) // 3600
    minutes = (uptime_seconds % 3600) // 60
    seconds = uptime_seconds % 60
    if days > 0:
        return f"{days}d {hours}h {minutes}m {seconds}s"
    elif hours > 0:
        return f"{hours}h {minutes}m {seconds}s"
    elif minutes > 0:
        return f"{minutes}m {seconds}s"
    else:
        return f"{seconds}s"

def create_progress_bar(value, max_val, length=12):
    filled = int((value / max_val) * length)
    return "█" * filled + "░" * (length - filled)

def get_effect_status(value, max_val):
    percentage = (value / max_val) * 100
    if percentage == 0:
        return "⚫ OFF"
    elif percentage <= 30:
        return "🟢 LIGHT"
    elif percentage <= 60:
        return "🟡 MEDIUM"
    elif percentage <= 80:
        return "🟠 STRONG"
    else:
        return "🔴 EXTREME"

# ==================== AUDIO ENGINE v8 (FIXED EQ + VECTORIZED DSP) ====================
#
# v7 ka bug: scipy.signal.biquad naam ka function scipy me hota hi nahi hai,
# isliye get_biquad_coeffs() har call pe exception kha kar identity filter
# (b=[1], a=[1]) return karta tha -> bass / mids / treble bilkul dead the.
# Ab coefficients RBJ audio-EQ-cookbook se banti hain (pure numpy, scipy ki
# zaroorat nahi) aur filter state frame-to-frame carry hoti hai, isliye
# har frame pe click bhi nahi aata.
#
# CPU: saare per-sample Python loops (echo, reverb, overdrive-tone, treble
# fallback) hata kar vectorized / numpy-slicing version lagaye gaye hain.

_filter_cache = {}
_filter_state = {}
_fir_cache = {}
_fir_state = {}
_fir_spec_cache = {}


def _biquad(kind, freq, q=0.707, gain_db=0.0, sr=48000):
    """RBJ audio-EQ-cookbook biquad coefficients. Pure numpy."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * np.pi * float(freq) / float(sr)
    cw, sw = np.cos(w0), np.sin(w0)
    alpha = sw / (2.0 * float(q))
    sA = np.sqrt(A)
    if kind == 'lowshelf':
        b = np.array([A * ((A + 1) - (A - 1) * cw + 2 * sA * alpha),
                      2 * A * ((A - 1) - (A + 1) * cw),
                      A * ((A + 1) - (A - 1) * cw - 2 * sA * alpha)])
        a = np.array([(A + 1) + (A - 1) * cw + 2 * sA * alpha,
                      -2 * ((A - 1) + (A + 1) * cw),
                      (A + 1) + (A - 1) * cw - 2 * sA * alpha])
    elif kind == 'highshelf':
        b = np.array([A * ((A + 1) + (A - 1) * cw + 2 * sA * alpha),
                      -2 * A * ((A - 1) + (A + 1) * cw),
                      A * ((A + 1) + (A - 1) * cw - 2 * sA * alpha)])
        a = np.array([(A + 1) - (A - 1) * cw + 2 * sA * alpha,
                      2 * ((A - 1) - (A + 1) * cw),
                      (A + 1) - (A - 1) * cw - 2 * sA * alpha])
    elif kind == 'peaking':
        b = np.array([1 + alpha * A, -2 * cw, 1 - alpha * A])
        a = np.array([1 + alpha / A, -2 * cw, 1 - alpha / A])
    elif kind == 'lowpass':
        b = np.array([(1 - cw) / 2.0, 1 - cw, (1 - cw) / 2.0])
        a = np.array([1 + alpha, -2 * cw, 1 - alpha])
    elif kind == 'highpass':
        b = np.array([(1 + cw) / 2.0, -(1 + cw), (1 + cw) / 2.0])
        a = np.array([1 + alpha, -2 * cw, 1 - alpha])
    else:
        raise ValueError(f"unknown filter: {kind}")
    return b / a[0], a / a[0]


def get_biquad_coeffs(filter_type, freq, Q=0.707, gain_db=0, sample_rate=48000):
    """Cached biquad coefficients. None = filter unavailable (identity)."""
    key = (filter_type, round(float(freq), 3), round(float(Q), 4),
           round(float(gain_db), 4), int(sample_rate))
    hit = _filter_cache.get(key)
    if hit is not None:
        return hit
    try:
        hit = _biquad(filter_type, freq, Q, gain_db, sample_rate)
    except Exception as e:
        logger.error(f"EQ coefficient error ({filter_type}, {gain_db}dB): {e}")
        return None
    if len(_filter_cache) > 256:
        _filter_cache.clear()
        _filter_state.clear()
    _filter_cache[key] = hit
    return hit


def _ir_len(a, max_taps=4096):
    """Kitne taps chahiye - sabse slow pole ke decay se decide hota hai."""
    try:
        poles = np.roots(np.asarray(a, dtype=np.float64))
        r = float(np.max(np.abs(poles))) if len(poles) else 0.0
        if not np.isfinite(r) or r >= 1.0:
            return max_taps
        n = int(np.ceil(np.log(1e-5) / np.log(max(r, 1e-12))))
        return int(min(max(n, 129), max_taps))
    except Exception:
        return 513


def _biquad_ir(b, a, taps):
    """Biquad ka impulse response (scipy na ho to isi se filtering hoti hai)."""
    ir = np.zeros(taps, dtype=np.float64)
    b0, b1, b2 = float(b[0]), float(b[1]), float(b[2])
    a1, a2 = float(a[1]), float(a[2])
    for n in range(taps):
        acc = 0.0
        if n == 0:
            acc += b0
        elif n == 1:
            acc += b1
        elif n == 2:
            acc += b2
        if n >= 1:
            acc -= a1 * ir[n - 1]
        if n >= 2:
            acc -= a2 * ir[n - 2]
        ir[n] = acc
    return ir


def _apply_biquad_fir(audio, key, b, a):
    """FFT overlap-add FIR - scipy na ho to bhi same response, click-free."""
    taps = _fir_cache.get(key)
    if taps is None:
        taps = _biquad_ir(b, a, _ir_len(a)).astype(np.float32)
        if len(_fir_cache) > 64:
            _fir_cache.clear()
            _fir_state.clear()
        _fir_cache[key] = taps
    tail_len = len(taps) - 1
    prev = _fir_state.get(key)
    if prev is None or len(prev) != tail_len:
        prev = np.zeros(tail_len, dtype=np.float32)
    buf = np.concatenate((prev, audio.astype(np.float32, copy=False)))
    n = audio.size
    nfft = 1 << int(np.ceil(np.log2(len(buf) + len(taps))))
    spec = np.fft.rfft(buf, nfft) * _fir_spec(key, taps, nfft)
    y = np.fft.irfft(spec, nfft)
    out = y[tail_len:tail_len + n].astype(np.float32, copy=False)
    _fir_state[key] = buf[-tail_len:] if tail_len else buf[:0]
    return out


def _fir_spec(key, taps, nfft):
    cached = _fir_spec_cache.get(key)
    if cached is not None and cached[0] == nfft:
        return cached[1]
    spec = np.fft.rfft(taps, nfft)
    _fir_spec_cache[key] = (nfft, spec)
    return spec


def _apply_biquad(audio, key, b, a):
    """Stateful biquad - state carry hoti hai isliye frame edges pe click nahi."""
    if not SCIPY_AVAILABLE:
        return _apply_biquad_fir(audio, key, b, a)
    n_state = max(len(a), len(b)) - 1
    zi = _filter_state.get(key)
    if zi is None or len(zi) != n_state:
        zi = np.zeros(n_state, dtype=np.float64)
    out, _filter_state[key] = signal.lfilter(b, a, audio, zi=zi)
    return out.astype(np.float32, copy=False)


def apply_eq_stage(audio, key, kind, freq, q=0.707, gain_db=0.0, sample_rate=48000):
    """Ek EQ stage lagao. key = state/coefficient cache ki identity."""
    co = get_biquad_coeffs(kind, freq, q, gain_db, sample_rate)
    if co is None:
        return audio
    return _apply_biquad(audio, key, co[0], co[1])


# ==================== ENHANCED AUDIO EFFECTS ====================

def apply_volume_boost_vectorized(audio_data, level):
    """Volume: 100 = unity (purana mapping jaisa hi)."""
    if level == 100:
        return audio_data
    return audio_data * (float(level) / 50.0)


def apply_bass_boost_optimized(audio_data, bass_level, sample_rate=48000):
    """Bass = lowshelf @ 60Hz (HTML amplifier jaisa), dB me, koi limit nahi."""
    if bass_level == 0:
        return audio_data
    return apply_eq_stage(audio_data, ('bass', float(bass_level)),
                          'lowshelf', 60.0, 0.707, float(bass_level), sample_rate)


def apply_mids_boost(audio_data, mids_level, sample_rate=48000):
    """Mids = peaking @ 1kHz Q=1."""
    if mids_level == 0:
        return audio_data
    return apply_eq_stage(audio_data, ('mids', float(mids_level)),
                          'peaking', 1000.0, 1.0, float(mids_level), sample_rate)


def apply_treble_boost_optimized(audio_data, treble_level, sample_rate=48000):
    """Treble = highshelf @ 8kHz, dB me, koi limit nahi."""
    if treble_level == 0:
        return audio_data
    return apply_eq_stage(audio_data, ('treble', float(treble_level)),
                          'highshelf', 8000.0, 0.707, float(treble_level), sample_rate)


def apply_overdrive(audio_data, overdrive_level, gain=1.0, tone=0.5):
    """Overdrive / distortion (sab vectorized, koi per-sample loop nahi)."""
    if overdrive_level == 0:
        return audio_data
    audio = audio_data.astype(np.float32, copy=True) / 32767.0
    drive = 0.5 + (float(overdrive_level) / 200.0)
    gain_scaled = float(gain) * (1.0 + float(overdrive_level) / 50.0)

    pos_threshold = 0.5 / drive
    neg_threshold = 0.7 / drive

    pos_mask = audio > pos_threshold
    if pos_mask.any():
        audio[pos_mask] = 1.0 - np.exp(-(audio[pos_mask] - pos_threshold) * drive * 2.0)
    neg_mask = audio < -neg_threshold
    if neg_mask.any():
        audio[neg_mask] = -1.0 + np.exp((audio[neg_mask] + neg_threshold) * drive * 1.5)

    if tone != 0.5:
        audio = apply_eq_stage(audio, ('od_tone', float(tone)),
                               'highshelf', 3000.0, 0.7, (float(tone) - 0.5) * 12.0)

    audio = np.clip(audio * gain_scaled, -1.0, 1.0)
    return audio * 32767.0


_reverb_state = {}


def apply_reverb(audio_data, room_size, damp=0.5):
    """Simple feedback-comb reverb - state persistent, loop-free."""
    if room_size == 0:
        return audio_data
    sample_rate = 48000
    delay_ms = 30.0 + (float(room_size) * 2.0)
    decay = 0.3 + (float(room_size) / 250.0)
    delay_samples = int(sample_rate * delay_ms / 1000.0)
    delay_samples = min(max(delay_samples, 1), sample_rate)
    wet = min(float(room_size) / 150.0, 0.8)

    wet_sig = _comb_delay(audio_data, _reverb_state, delay_samples, decay, feedback=0.5)
    return audio_data * (1.0 - wet) + wet_sig * wet


def apply_stereo_width(audio_data, width):
    """Stereo width (mono input par no-op)."""
    if width == 0 or audio_data.ndim < 2:
        return audio_data
    if audio_data.shape[1] == 2:
        left = audio_data[:, 0].astype(np.float32)
        right = audio_data[:, 1].astype(np.float32)
        mid = (left + right) / 2.0
        side = (left - right) / 2.0
        side = side * (1.0 + (float(width) / 100.0))
        new_left = np.clip(mid + side, -32768, 32767)
        new_right = np.clip(mid - side, -32768, 32767)
        return np.column_stack([new_left, new_right]).astype(np.float32)
    return audio_data


def apply_soft_gain_optimized(audio_data, gain_level):
    """Aggressive gain - koi compressor / limiter nahi (purana mapping)."""
    if gain_level <= 0:
        return audio_data
    return audio_data * (2.0 + (float(gain_level) / 40.0))


# ==================== ECHO (VECTORIZED CIRCULAR DELAY) ====================

def _comb_delay(audio, state, delay_samples, decay, feedback=1.0):
    """Circular-buffer feedback delay. Ek bhi per-sample Python loop nahi."""
    delay_samples = int(max(1, delay_samples))
    buf = state.get('buffer')
    if buf is None or buf.size != delay_samples:
        buf = np.zeros(delay_samples, dtype=np.float32)
        state['buffer'] = buf
        state['index'] = 0
    idx = int(state.get('index', 0)) % delay_samples

    out = audio.astype(np.float32, copy=True)
    n = out.size
    start = 0
    while start < n:
        take = min(n - start, delay_samples - idx)
        chunk = out[start:start + take]
        delayed = buf[idx:idx + take]
        chunk += decay * delayed
        np.clip(chunk, -32768.0, 32767.0, out=chunk)
        buf[idx:idx + take] = chunk * feedback
        start += take
        idx = (idx + take) % delay_samples
    state['index'] = idx
    return out


def apply_echo_optimized(audio_data, echo_state, config):
    """Echo with circular buffer. decay <= 0.01 -> effect off (CPU bachao)."""
    decay = float(config.get('echo_decay', 0.0) or 0.0)
    if decay <= 0.01:
        return audio_data
    delay_ms = max(1.0, float(config.get('echo_delay', 70) or 70))
    delay_samples = int(48000 * delay_ms / 1000.0)
    delay_samples = min(max(delay_samples, 1), 48000 * 5)
    return _comb_delay(audio_data, echo_state, delay_samples, decay, feedback=1.0)


def apply_frequency_shifter_optimized(audio_data, config):
    """Legacy helper - pipeline se hata diya gaya (inaudible + CPU waste)."""
    return audio_data


# ==================== MAIN PROCESSING PIPELINE ====================

def process_audio_pipeline(audio_data, config=None):
    """
    Ek hi float32 pass, sirf last me ek baar clip + int16 convert.
    v7 me har stage int16 -> float -> int16 round trip karti thi.
    """
    if config is None:
        config = audio_config
    if audio_data is None or len(audio_data) == 0:
        return audio_data

    try:
        x = np.asarray(audio_data, dtype=np.float32)
        if x.ndim > 1:
            x = x.reshape(-1)

        pre_gain = config.get('pre_gain', 1.0)
        if pre_gain and pre_gain != 1.0:
            x = x * float(pre_gain)

        volume = config.get('volume', 100)
        if volume != 100:
            x = apply_volume_boost_vectorized(x, volume)

        if config.get('bass', 0):
            x = apply_bass_boost_optimized(x, config['bass'])
        if config.get('mids', 0):
            x = apply_mids_boost(x, config['mids'])
        if config.get('treble', 0):
            x = apply_treble_boost_optimized(x, config['treble'])
        if config.get('gain', 0) > 0:
            x = apply_soft_gain_optimized(x, config['gain'])
        if config.get('overdrive', 0) > 0:
            x = apply_overdrive(x, config['overdrive'],
                                config.get('overdrive_gain', 1.0),
                                config.get('overdrive_tone', 0.5))
        if config.get('reverb_room', 0) > 0:
            x = apply_reverb(x, config['reverb_room'], config.get('reverb_damp', 0.5))
        if config.get('lowpass', False):
            x = apply_eq_stage(x, ('lowpass', 0), 'lowpass', 12000.0, 0.707, 0.0)
        if config.get('highpass', False):
            x = apply_eq_stage(x, ('highpass', 0), 'highpass', 40.0, 0.707, 0.0)
        if config.get('stereo_width', 0):
            x = apply_stereo_width(x, config['stereo_width'])

        return np.clip(x, -32768, 32767).astype(np.int16)
    except Exception as e:
        logger.error(f"Audio processing error: {e}")
        return audio_data

# ==================== STREAM HEALTH / ANTI-STALL ====================

STREAM_STATS = {}
SOURCE_HEALTH = {'last_frame': 0.0, 'last_refresh': 0.0, 'frames': 0}
_LOG_THROTTLE = {}
_watchdog_task = None

ANTISTALL = {
    'enabled': True,
    # PULSE: source VC wale account ka mic off -> on, har pulse_ms me.
    # Bilkul wahi jo manually karte ho, bas lagatar chalta rehta hai.
    'pulse_ms': 1000,           # 0 = pulse band (sirf stall-based refresh)
    'cycle_gap_ms': 30,         # mic off kitni der rahe (gap = jitna chhota utna smooth)
    'rotate': True,             # har pulse ke saath ek target bhi re-arm karo
    'target_stall_ms': 1000,    # itne ms tak koi target frame na paaye -> usko refresh
    'source_stall_ms': 1500,    # pulse off ho to: source mic itni der chup -> re-arm
    'cooldown_ms': 1500,        # same target ko baar baar refresh na karo
    'keepalive_sec': 0,         # pulse off ho to: itne sec baad rotation (0 = off)
    'interval': 0.25,           # watchdog tick
}

# Pulse ka runtime state
_PULSE = {'last': 0.0, 'cycles': 0, 'rotate_idx': 0, 'fail_streak': 0,
          'off_api': None, 'on_api': None}

_echo_state = {}


def _log_throttled(key, msg, every=10.0):
    now = time.monotonic()
    if now - _LOG_THROTTLE.get(key, 0.0) >= every:
        _LOG_THROTTLE[key] = now
        logger.warning(msg)


def _stat_key(call_obj, chat_id):
    return (id(call_obj), int(chat_id))


def _stat(call_obj, chat_id):
    key = _stat_key(call_obj, chat_id)
    st = STREAM_STATS.get(key)
    if st is None:
        now = time.monotonic()
        st = {'last_send': now, 'last_ok': now, 'last_refresh': now,
              'sends': 0, 'fails': 0, 'refreshes': 0, 'label': 'main'}
        STREAM_STATS[key] = st
    return st


def _mark_sent(call_obj, chat_id, label='main'):
    st = _stat(call_obj, chat_id)
    now = time.monotonic()
    st['last_send'] = now
    st['last_ok'] = now
    st['sends'] += 1
    st['label'] = label


def _mark_failed(call_obj, chat_id):
    st = _stat(call_obj, chat_id)
    st['fails'] += 1


def _iter_targets():
    """(call_obj, chat_id, chats_set, label) - main + saare selected userbots."""
    out = []
    for chat_id in list(forward_chats):
        out.append((call_py, chat_id, forward_chats, 'main'))
    for slot, ub in get_selected_userbots():
        c = ub.get('call_py')
        fs = ub.get('forward_chats') or set()
        if not c:
            continue
        for chat_id in list(fs):
            out.append((c, chat_id, fs, f'ub{slot}'))
    return out


async def _send_one(call_obj, chat_id, payload, chats_set, label='main'):
    """Ek target ko frame bhejo + health track karo."""
    try:
        await call_obj.send_frame(chat_id, Device.MICROPHONE, payload)
        _mark_sent(call_obj, chat_id, label)
    except Exception as e:
        _mark_failed(call_obj, chat_id)
        err = str(e).lower()
        if "not found" in err or "invalid" in err or "not in" in err:
            chats_set.discard(chat_id)
            logger.warning(f"[{label}] {chat_id} hata diya (stream gone)")
        else:
            _log_throttled(f"send:{label}:{chat_id}", f"[{label}] send fail {chat_id}: {e}")


# ==================== STEALTH / MIC-BLINK ====================
# Doosron ko userbot MUTED dikhe, par audio phir bhi jaata rahe.
# Mic ka "muted" flag sirf signalling hai (phone.editGroupCallParticipant).
# Audio alag RTP stream (send_frame) se jaata hai, isliye flag muted rakhne
# se awaaz nahi rukti - bilkul WeBGram ke MicBlink jaisa.

STEALTH = {
    'enabled': False,
    'reassert_sec': 45,      # itne sec me muted flag dobara assert karo
    'ok': 0,
    'fail': 0,
    'last_error': None,
    'last_ok_ts': 0.0,
}
_gcall_cache = {}


def _app_for_call(call_obj):
    """Is PyTgCalls object ka pyrogram Client kaun hai."""
    if call_obj is call_py:
        return user_app
    for _, ub in get_selected_userbots():
        if ub.get('call_py') is call_obj:
            return ub.get('user_app')
    for _, dc in list(dynamic_clients.items()):
        if dc.get('call_py') is call_obj:
            return dc.get('user_app')
    return None


async def _input_group_call(app, chat_id, force=False):
    """Chat ka InputGroupCall (120s cache ke saath)."""
    if not RAW_OK:
        return None
    key = (id(app), int(chat_id))
    now = time.monotonic()
    hit = _gcall_cache.get(key)
    if hit and not force and now - hit[1] < 120:
        return hit[0]
    call = None
    try:
        peer = await app.resolve_peer(chat_id)
        if isinstance(peer, raw_types.InputPeerChannel):
            full = await app.invoke(raw_functions.channels.GetFullChannel(channel=peer))
            call = getattr(full.full_chat, 'call', None)
        elif isinstance(peer, raw_types.InputPeerChat):
            full = await app.invoke(raw_functions.messages.GetFullChat(chat_id=peer.chat_id))
            call = getattr(full.full_chat, 'call', None)
    except Exception as e:
        _log_throttled(f"gcall:{chat_id}", f"group call resolve fail {chat_id}: {e}", 30.0)
        return None
    if call is not None:
        _gcall_cache[key] = (call, now)
    return call


async def set_participant_muted(call_obj, chat_id, muted=True):
    """Apna muted flag set karo - audio stream ko chhue bina."""
    if not RAW_OK:
        STEALTH['last_error'] = "pyrogram.raw available nahi hai"
        return False
    app = _app_for_call(call_obj)
    if app is None:
        STEALTH['last_error'] = "is call object ka app nahi mila"
        return False
    for attempt in (0, 1):
        call = await _input_group_call(app, chat_id, force=bool(attempt))
        if call is None:
            continue
        try:
            req = raw_functions.phone.EditGroupCallParticipant(
                call=call,
                participant=raw_types.InputPeerSelf(),
                muted=bool(muted),
            )
        except TypeError as e:
            STEALTH['last_error'] = f"request build fail: {e}"
            return False
        try:
            await app.invoke(req)
            STEALTH['ok'] += 1
            STEALTH['last_ok_ts'] = time.monotonic()
            STEALTH['last_error'] = None
            return True
        except Exception as e:
            STEALTH['fail'] += 1
            STEALTH['last_error'] = f"{type(e).__name__}: {e}"[:120]
            _log_throttled(f"stealth:{chat_id}", f"stealth fail {chat_id}: {e}", 30.0)
    return False


async def _apply_stealth(call_obj, chat_id):
    """Target chat me muted flag laga do (source chat chhod ke)."""
    if not STEALTH['enabled'] or chat_id == RECORD_SOURCE:
        return False
    ok = await set_participant_muted(call_obj, chat_id, True)
    st = _stat(call_obj, chat_id)
    st['stealth_ts'] = time.monotonic()
    st['stealth_ok'] = ok
    return ok


async def _after_join_state(call_obj, chat_id):
    """Join/refresh ke baad: stealth on to muted dikhao, warna unmute karo."""
    if STEALTH['enabled'] and chat_id != RECORD_SOURCE:
        await _apply_stealth(call_obj, chat_id)
    else:
        await _try_unmute_self(call_obj, chat_id)


async def _refresh_stream(call_obj, chat_id):
    """Outgoing stream dobara register karo - yahi manual 'mic off/on' ka asar hai."""
    try:
        await call_obj.play(chat_id, MediaStream(ExternalMedia.AUDIO, AUDIO_PARAMETERS))
        await _after_join_state(call_obj, chat_id)
        return True
    except NoActiveGroupCall:
        return False
    except Exception as e:
        _log_throttled(f"refresh:{chat_id}", f"refresh fail {chat_id}: {e}", 15.0)
        return False


async def refresh_source_stream():
    """Source recording stream re-arm (source id ka mic off/on)."""
    ok = await _refresh_stream(call_py, RECORD_SOURCE)
    if ok and is_recording:
        try:
            await call_py.record(RECORD_SOURCE, RecordStream(True, AUDIO_PARAMETERS))
        except Exception as e:
            _log_throttled('srcrec', f"source re-record fail: {e}", 15.0)
    SOURCE_HEALTH['last_refresh'] = time.monotonic()
    return ok


async def _set_mic(call_obj, chat_id, on):
    """Best-effort mic on/off - jo bhi API available ho wahi try karo."""
    for name, args in (
        ("unmute" if on else "mute", (chat_id,)),
        ("unmute" if on else "mute", ()),
        ("set_is_mute", (not on,)),
        ("resume_stream" if on else "pause_stream", (chat_id,)),
    ):
        fn = getattr(call_obj, name, None)
        if not callable(fn):
            continue
        try:
            await fn(*args)
            return name
        except TypeError:
            continue
        except Exception:
            continue
    return None


async def pulse_source_mic():
    """
    Source VC ke account ka mic OFF -> ON cycle.
    Yahi wahi cheez hai jo manually karte ho, bas har pulse_ms me apne aap.
    Isse source ka mic stream server par dobara register hota hai aur
    hamara audio wapas flow hone lagta hai.
    """
    gap = max(0, int(ANTISTALL['cycle_gap_ms'])) / 1000.0

    off_api = await _set_mic(call_py, RECORD_SOURCE, False)
    if gap:
        await asyncio.sleep(gap)
    on_api = await _set_mic(call_py, RECORD_SOURCE, True)
    await _try_unmute_self(call_py, RECORD_SOURCE)

    # mic capture dobara register
    if is_recording:
        try:
            await call_py.record(RECORD_SOURCE, RecordStream(True, AUDIO_PARAMETERS))
            _PULSE['fail_streak'] = 0
        except Exception as e:
            _PULSE['fail_streak'] += 1
            _log_throttled('pulse-rec', f"pulse record re-arm fail: {e}", 20.0)
            if _PULSE['fail_streak'] >= 5:
                ANTISTALL['pulse_ms'] = 0
                logger.error("AntiStall: pulse 5 baar fail hua - pulse auto-off kar diya")

    _PULSE['cycles'] += 1
    _PULSE['last'] = time.monotonic()
    _PULSE['off_api'] = off_api
    _PULSE['on_api'] = on_api
    SOURCE_HEALTH['last_refresh'] = _PULSE['last']
    return off_api, on_api


async def _rotate_target(targets):
    """Har pulse ke saath ek target re-arm - round robin, sabko baari milti hai."""
    if not targets:
        return None
    idx = _PULSE['rotate_idx'] % len(targets)
    _PULSE['rotate_idx'] = (idx + 1) % len(targets)
    call_obj, chat_id, chats_set, label = targets[idx]
    st = _stat(call_obj, chat_id)
    st['last_refresh'] = time.monotonic()
    st['refreshes'] += 1
    await _refresh_stream(call_obj, chat_id)
    return label, chat_id


async def _antistall_tick():
    """
    1) PULSE  : source mic off -> on (manual trick, automated, har pulse_ms)
    2) STALL  : jis target ne frames lena band kiya -> turant refresh
    3) ROTATE : har pulse ke saath ek target bhi re-arm
    """
    if not ANTISTALL['enabled'] or is_muted:
        return
    targets = _iter_targets()
    now = time.monotonic()
    pulse = ANTISTALL['pulse_ms'] / 1000.0
    cooldown = ANTISTALL['cooldown_ms'] / 1000.0

    # 1) PULSE - yahi asli fix hai
    if is_recording and pulse > 0 and now - _PULSE['last'] >= pulse:
        await pulse_source_mic()
        now = time.monotonic()
        if targets and ANTISTALL['rotate']:
            await _rotate_target(targets)

    if not targets:
        return

    # 2) Source chup (sirf jab pulse off ho - warna pulse khud sambhal leta hai)
    if (is_recording and pulse <= 0 and SOURCE_HEALTH['last_frame'] > 0
            and now - SOURCE_HEALTH['last_frame'] > ANTISTALL['source_stall_ms'] / 1000.0
            and now - SOURCE_HEALTH['last_refresh'] > cooldown):
        SOURCE_HEALTH['last_refresh'] = now
        logger.warning(
            f"AntiStall: source {now - SOURCE_HEALTH['last_frame']:.1f}s se chup - re-arm"
        )
        await refresh_source_stream()

    # 3) Jis target ne frames lena band kar diya -> sirf usi ko refresh karo
    tgt_stall = ANTISTALL['target_stall_ms'] / 1000.0
    stalled = []
    for call_obj, chat_id, chats_set, label in targets:
        st = _stat(call_obj, chat_id)
        if now - st['last_send'] > tgt_stall and now - st['last_refresh'] > cooldown:
            stalled.append((call_obj, chat_id, label))
    for call_obj, chat_id, label in stalled:
        st = _stat(call_obj, chat_id)
        st['last_refresh'] = time.monotonic()
        st['refreshes'] += 1
        ok = await _refresh_stream(call_obj, chat_id)
        logger.info(f"AntiStall: [{label}] {chat_id} refresh ({'ok' if ok else 'fail'})")
        await asyncio.sleep(0.05)   # stagger - sab ek saath mic off/on na karein

    # 4) Stealth: muted flag dobara assert (server kabhi reset kar deta hai)
    if STEALTH['enabled']:
        reassert = float(STEALTH['reassert_sec'])
        for call_obj, chat_id, chats_set, label in targets:
            if chat_id == RECORD_SOURCE:
                continue
            st = _stat(call_obj, chat_id)
            if now - st.get('stealth_ts', 0.0) >= reassert:
                await _apply_stealth(call_obj, chat_id)
                await asyncio.sleep(0.02)

    # 5) Pulse off ho to purana keepalive rotation
    keepalive = float(ANTISTALL['keepalive_sec'])
    if pulse <= 0 and keepalive > 0:
        cand = None
        cand_age = -1.0
        for call_obj, chat_id, chats_set, label in targets:
            st = _stat(call_obj, chat_id)
            age = now - st['last_refresh']
            if age >= keepalive and age > cand_age:
                cand = (call_obj, chat_id, label)
                cand_age = age
        if cand is not None:
            st = _stat(cand[0], cand[1])
            st['last_refresh'] = time.monotonic()
            st['refreshes'] += 1
            await _refresh_stream(cand[0], cand[1])


async def _antistall_loop():
    logger.info("AntiStall watchdog chalu")
    while True:
        try:
            await asyncio.sleep(float(ANTISTALL['interval']))
            await _antistall_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _log_throttled('watchdog', f"watchdog error: {e}", 20.0)


def ensure_watchdog():
    """Watchdog ek hi baar start hota hai; loop ready ho tab call karo."""
    global _watchdog_task
    if _watchdog_task is not None and not _watchdog_task.done():
        return _watchdog_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.get_event_loop()
    _watchdog_task = loop.create_task(_antistall_loop())
    return _watchdog_task


# ==================== MAIN AUDIO FORWARDER ====================

async def _handle_source_frames(update):
    """Source VC ke mic frames mix karke saare targets ko parallel bhejo."""
    if is_muted or update.chat_id != RECORD_SOURCE:
        return
    targets = _iter_targets()
    if not targets or not update.frames:
        return

    SOURCE_HEALTH['last_frame'] = time.monotonic()
    SOURCE_HEALTH['frames'] += 1

    frame_length = len(update.frames[0].frame) // 2
    if frame_length == 0:
        return

    if len(update.frames) == 1:
        mixed = np.frombuffer(update.frames[0].frame, dtype=np.int16)
        if mixed.size != frame_length:
            return
    else:
        acc = np.zeros(frame_length, dtype=np.int32)
        valid = 0
        for frame_data in update.frames:
            try:
                samples = np.frombuffer(frame_data.frame, dtype=np.int16)
            except Exception:
                continue
            if samples.size == frame_length:
                acc += samples
                valid += 1
        if valid == 0:
            return
        mixed = (acc // valid).astype(np.int16)

    processed = process_audio_pipeline(mixed, audio_config)
    processed = apply_echo_optimized(processed, _echo_state, audio_config)
    payload = processed.tobytes()

    tasks = [
        _send_one(call_obj, chat_id, payload, chats_set, label)
        for call_obj, chat_id, chats_set, label in targets
    ]
    await asyncio.gather(*tasks, return_exceptions=True)


@call_py.on_update(pytg_filters.stream_frame(Direction.INCOMING, Device.MICROPHONE))
async def audio_forwarder(_, update: StreamFrames):
    try:
        await _handle_source_frames(update)
    except Exception as e:
        _log_throttled('handler', f"Audio handler error: {e}", 10.0)


# ==================== CACHE CHAT ====================

async def cache_chat_info(chat_id, user_app_obj=None):
    """Resolve chat for the given client (main or extra userbot)."""
    app = user_app_obj or user_app
    try:
        logger.info(f"Caching chat info for {chat_id}...")
        try:
            chat = await app.get_chat(chat_id)
            chat_title = chat.title if hasattr(chat, 'title') else str(chat_id)
            logger.info(f"✅ Cached: {chat_id} - {chat_title}")
            return True
        except (PeerIdInvalid, ValueError) as e:
            logger.debug(f"Direct get_chat failed: {e}")
            try:
                async for dialog in app.get_dialogs(limit=80):
                    if dialog.chat.id == chat_id:
                        logger.info(f"✅ Found in dialogs: {chat_id}")
                        return True
            except Exception:
                pass
            # last try: join by id won't work, but peer might still be usable after play
            logger.warning(f"⚠️ Chat {chat_id} not fully cached, will still try play()")
            return True
    except Exception as e:
        logger.error(f"Cache error for {chat_id}: {e}")
        return True  # don't block join solely on cache failure

async def _try_unmute_self(call_py_obj, chat_id):
    """Best-effort unmute so others can hear this userbot in the VC."""
    try:
        # pytgcalls variants
        if hasattr(call_py_obj, "unmute"):
            await call_py_obj.unmute()
            return
        if hasattr(call_py_obj, "mute"):
            await call_py_obj.mute(False)
            return
        if hasattr(call_py_obj, "set_is_mute"):
            await call_py_obj.set_is_mute(False)
            return
    except Exception as e:
        logger.debug(f"unmute helper failed for {chat_id}: {e}")

async def join_call_safe(chat_id, call_py_obj=None, user_app_obj=None):
    if call_py_obj is None:
        call_py_obj = call_py
    if user_app_obj is None:
        user_app_obj = user_app
    try:
        await cache_chat_info(chat_id, user_app_obj)
        try:
            await call_py_obj.play(
                chat_id,
                MediaStream(ExternalMedia.AUDIO, AUDIO_PARAMETERS),
            )
            await _after_join_state(call_py_obj, chat_id)
            return True, None
        except NoActiveGroupCall:
            return False, "No active voice chat"
        except Exception as e:
            error_msg = str(e)
            if "already participating" in error_msg.lower():
                # still ensure stream + unmute
                try:
                    await call_py_obj.play(
                        chat_id,
                        MediaStream(ExternalMedia.AUDIO, AUDIO_PARAMETERS),
                    )
                except Exception:
                    pass
                await _after_join_state(call_py_obj, chat_id)
                return True, None
            return False, error_msg
    except Exception as e:
        return False, str(e)

# ==================== DYNAMIC AUDIO FORWARDER ====================

async def dynamic_audio_forwarder(client_data):
    call_py_obj = client_data['call_py']
    forward_chats_set = client_data['forward_chats']
    record_source = client_data['record_source']
    is_muted_local = client_data['is_muted']
    config = client_data['audio_config']
    lock = client_data['lock']
    echo_state = {}

    @call_py_obj.on_update(pytg_filters.stream_frame(Direction.INCOMING, Device.MICROPHONE))
    async def handler(_, update: StreamFrames):
        if is_muted_local or update.chat_id != record_source or not forward_chats_set:
            return
        async with lock:
            try:
                if not update.frames:
                    return
                frame_length = len(update.frames[0].frame) // 2
                mixed_acc = np.zeros(frame_length, dtype=np.int32)
                valid_frames = 0
                for frame_data in update.frames:
                    try:
                        source_samples = np.frombuffer(frame_data.frame, dtype=np.int16)
                        if len(source_samples) == frame_length:
                            mixed_acc += source_samples.astype(np.int32)
                            valid_frames += 1
                    except Exception:
                        continue
                if valid_frames == 0:
                    return
                mixed_acc //= valid_frames
                mixed_output = np.clip(mixed_acc, -32768, 32767).astype(np.int16)
                processed_output = process_audio_pipeline(mixed_output, config)
                processed_output = apply_echo_optimized(processed_output, echo_state, config)
                mixed_bytes = processed_output.tobytes()
                for chat_id in list(forward_chats_set):
                    try:
                        await call_py_obj.send_frame(chat_id, Device.MICROPHONE, mixed_bytes)
                    except Exception as e:
                        logger.debug(f"Dynamic send error to {chat_id}: {e}")
                        if "not found" in str(e).lower() or "invalid" in str(e).lower():
                            forward_chats_set.discard(chat_id)
                            logger.warning(f"Dynamic removed {chat_id}")
            except Exception as e:
                logger.error(f"Dynamic handler error: {e}")

    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        logger.info(f"Dynamic client task cancelled for {client_data['user_id']}")
        raise

async def start_dynamic_client(user_id, api_id, api_hash, string_session, record_groupid):
    async with dynamic_clients_lock:
        if user_id in dynamic_clients:
            return False, "Already running"
    try:
        user_app_dyn = Client(
            f"dynamic_{user_id}",
            api_id=api_id,
            api_hash=api_hash,
            session_string=string_session
        )
        await user_app_dyn.start()
        call_py_dyn = PyTgCalls(user_app_dyn)
        await call_py_dyn.start()

        client_data = {
            'user_id': user_id,
            'user_app': user_app_dyn,
            'call_py': call_py_dyn,
            'record_source': int(record_groupid),
            'forward_chats': set(),
            'is_muted': False,
            'is_recording': False,
            'audio_config': audio_config.copy(),
            'lock': asyncio.Lock(),
            'task': None,
        }

        task = asyncio.create_task(dynamic_audio_forwarder(client_data))
        client_data['task'] = task

        async with dynamic_clients_lock:
            dynamic_clients[user_id] = client_data

        success, error = await join_call_safe(record_groupid, call_py_dyn, user_app_dyn)
        if success:
            await call_py_dyn.record(record_groupid, RecordStream(True, AUDIO_PARAMETERS))
            client_data['is_recording'] = True
            logger.info(f"Dynamic client {user_id} started, recording from {record_groupid}")
        else:
            logger.warning(f"Dynamic client {user_id} could not join: {error}")

        return True, "Dynamic client started"
    except Exception as e:
        logger.error(f"Failed to start dynamic client {user_id}: {e}")
        return False, str(e)

async def stop_dynamic_client(user_id):
    async with dynamic_clients_lock:
        client_data = dynamic_clients.pop(user_id, None)
    if client_data is None:
        return False, "Not found"
    try:
        if client_data['task']:
            client_data['task'].cancel()
            try:
                await client_data['task']
            except asyncio.CancelledError:
                pass
        for chat in list(client_data['forward_chats']):
            try:
                await client_data['call_py'].leave_call(chat)
            except Exception:
                pass
        try:
            await client_data['call_py'].leave_call(client_data['record_source'])
        except Exception:
            pass
        try:
            await client_data['call_py'].stop()
        except Exception:
            pass
        try:
            await client_data['user_app'].stop()
        except Exception:
            pass
        logger.info(f"Dynamic client {user_id} stopped")
        return True, "Stopped"
    except Exception as e:
        logger.error(f"Error stopping dynamic client {user_id}: {e}")
        return False, str(e)

async def dynamic_join(user_id, target_chat):
    async with dynamic_clients_lock:
        client_data = dynamic_clients.get(user_id)
    if client_data is None:
        return False, "No dynamic client for this user"
    if target_chat in client_data['forward_chats']:
        return False, "Already forwarding there"
    if target_chat == client_data['record_source']:
        return False, "Cannot forward to source"
    success, error = await join_call_safe(target_chat, client_data['call_py'], client_data['user_app'])
    if success:
        client_data['forward_chats'].add(target_chat)
        return True, "Joined"
    else:
        return False, error

# ==================== BOT COMMANDS ====================

# ---- USER MANAGEMENT COMMANDS ----

@bot_app.on_message(pyro_filters.command("approve") & pyro_filters.user(OWNER_ID))
async def cmd_approve(client, message):
    try:
        user_id = None
        user_mention = None
        username = None
        first_name = None
        if message.reply_to_message:
            user = message.reply_to_message.from_user
            user_id = user.id
            user_mention = user.mention
            username = user.username or "No username"
            first_name = user.first_name or "Unknown"
        else:
            parts = message.text.split()
            if len(parts) < 2:
                await message.reply(
                    "❌ **Usage:** `/approve` (reply to a user)\n"
                    "Or: `/approve <user_id>`"
                )
                return
            try:
                user_id = int(parts[1])
                try:
                    user = await client.get_users(user_id)
                    user_mention = user.mention
                    username = user.username or "No username"
                    first_name = user.first_name or "Unknown"
                except Exception:
                    user_mention = f"User {user_id}"
                    username = "Unknown"
                    first_name = "Unknown"
            except ValueError:
                await message.reply("❌ **Invalid user ID format!**")
                return
        if user_id in approved_users:
            await message.reply(
                f"ℹ️ **User already approved!**\n\n"
                f"👤 {user_mention}\n"
                f"🆔 `{user_id}`"
            )
            return
        approved_users.add(user_id)
        save_state()
        approve_msg = f"""
✅ **User approved successfully!**

━━━━━━━━━━━━━━━━━━━━
👤 **Name:** {first_name} ({user_mention})
🆔 **ID:** `{user_id}`
📛 **Username:** @{username}
📊 **Status:** 🟢 Approved
━━━━━━━━━━━━━━━━━━━━

🎯 **They can now use the bot commands!**
"""
        await message.reply(approve_msg)
        logger.info(f"User {user_id} approved by owner")
    except Exception as e:
        await message.reply(f"❌ **Error:** `{str(e)}`")

@bot_app.on_message(pyro_filters.command("disapprove") & pyro_filters.user(OWNER_ID))
async def cmd_disapprove(client, message):
    try:
        user_id = None
        user_mention = None
        if message.reply_to_message:
            user = message.reply_to_message.from_user
            user_id = user.id
            user_mention = user.mention
        else:
            parts = message.text.split()
            if len(parts) < 2:
                await message.reply(
                    "❌ **Usage:** `/disapprove` (reply to a user)\n"
                    "Or: `/disapprove <user_id>`"
                )
                return
            try:
                user_id = int(parts[1])
                try:
                    user = await client.get_users(user_id)
                    user_mention = user.mention
                except Exception:
                    user_mention = f"User {user_id}"
            except ValueError:
                await message.reply("❌ **Invalid user ID format!**")
                return
        if user_id not in approved_users:
            await message.reply(
                f"ℹ️ **User not found in approved list!**\n\n"
                f"👤 {user_mention}\n"
                f"🆔 `{user_id}`"
            )
            return
        approved_users.discard(user_id)
        save_state()
        disapprove_msg = f"""
❌ **User disapproved!**

━━━━━━━━━━━━━━━━━━━━
👤 **Name:** {user_mention}
🆔 **ID:** `{user_id}`
📊 **Status:** 🔴 Removed
━━━━━━━━━━━━━━━━━━━━

🚫 **They can no longer use the bot commands!**
"""
        await message.reply(disapprove_msg)
        logger.info(f"User {user_id} disapproved by owner")
    except Exception as e:
        await message.reply(f"❌ **Error:** `{str(e)}`")

@bot_app.on_message(pyro_filters.command("userlist") & pyro_filters.user(OWNER_ID))
async def cmd_userlist(client, message):
    try:
        if not approved_users:
            await message.reply(
                "📭 **No users are approved yet.**\n\n"
                "Use `/approve` to add users."
            )
            return
        user_list = []
        total = len(approved_users)
        processed = 0
        for user_id in approved_users:
            processed += 1
            try:
                user = await client.get_users(user_id)
                username = f"@{user.username}" if user.username else "No username"
                mention = user.mention
                user_list.append(f"• {mention}\n  🆔 `{user_id}` | {username}")
            except Exception:
                user_list.append(f"• User `{user_id}` (⚠️ could not fetch)")
        response = f"""
📋 **Approved Users**

━━━━━━━━━━━━━━━━━━━━
📊 **Total:** {total} users
📈 **Processed:** {processed}/{total}
━━━━━━━━━━━━━━━━━━━━

"""
        response += "\n\n".join(user_list)
        response += f"\n\n━━━━━━━━━━━━━━━━━━━━\n✅ **Total:** {total}"
        buttons = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="refresh_userlist"),
                InlineKeyboardButton("📊 Stats", callback_data="userlist_stats"),
            ],
            [
                InlineKeyboardButton("⬅️ Back", callback_data="back_start"),
            ]
        ])
        if len(response) > 4000:
            parts = [response[i:i+4000] for i in range(0, len(response), 4000)]
            for i, part in enumerate(parts):
                if i == len(parts) - 1:
                    await message.reply(part, reply_markup=buttons)
                else:
                    await message.reply(part)
        else:
            await message.reply(response, reply_markup=buttons)
    except Exception as e:
        await message.reply(f"❌ **Error:** `{str(e)}`")

# ==================== CUSTOM BUTTON STYLING ====================

class ButtonStyle:
    PRIMARY = "bg_primary"
    SUCCESS = "bg_success"
    DANGER = "bg_danger"

def styled_button(text: str, callback_data: str = None, url: str = None, style: str = ButtonStyle.PRIMARY) -> InlineKeyboardButton:
    if url:
        btn = InlineKeyboardButton(text=text, url=url)
    else:
        btn = InlineKeyboardButton(text=text, callback_data=callback_data)
    btn.__dict__["style"] = style
    return btn

def build_keyboard(buttons: list, row_width: int = 2) -> InlineKeyboardMarkup:
    rows, row = [], []
    for btn in buttons:
        if len(btn) == 4:
            text, callback, style, url = btn
            if style not in [ButtonStyle.PRIMARY, ButtonStyle.SUCCESS, ButtonStyle.DANGER]:
                style = ButtonStyle.PRIMARY
            row.append(styled_button(text, callback_data=callback, url=url, style=style))
        elif len(btn) == 3:
            text, callback, style = btn
            if style not in [ButtonStyle.PRIMARY, ButtonStyle.SUCCESS, ButtonStyle.DANGER]:
                style = ButtonStyle.PRIMARY
            row.append(styled_button(text, callback_data=callback, style=style))
        else:
            text, callback = btn[0], btn[1]
            row.append(styled_button(text, callback_data=callback, style=ButtonStyle.PRIMARY))
        if len(row) >= row_width:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)

# ==================== CALLBACK HANDLERS (NON-PANEL) ====================

@bot_app.on_callback_query(~pyro_filters.regex(r"^panel_"))
async def handle_callbacks(client, callback_query: CallbackQuery):
    data = callback_query.data
    user_id = callback_query.from_user.id
    if user_id != OWNER_ID and user_id not in approved_users:
        await callback_query.answer("⛔ Unauthorized!", show_alert=True)
        return
    await callback_query.answer()
    if data == "refresh_userlist":
        if not approved_users:
            keyboard = build_keyboard([
                ("➕ Approve", "help_info", ButtonStyle.SUCCESS),
                ("🏠 Home", "back_start", ButtonStyle.PRIMARY)
            ], row_width=2)
            await callback_query.edit_message_text(
                "📭 **No users are approved yet.**",
                reply_markup=keyboard
            )
            return
        user_list = []
        for uid in approved_users:
            try:
                user = await client.get_users(uid)
                username = f"@{user.username}" if user.username else "No username"
                mention = user.mention
                user_list.append(f"• {mention}\n  🆔 `{uid}` | {username}")
            except Exception:
                user_list.append(f"• User `{uid}` (⚠️ could not fetch)")
        response = f"""
📋 **Approved Users** (🔄 Refreshed)
━━━━━━━━━━━━━━━━━━━━
📊 **Total:** {len(approved_users)} users
━━━━━━━━━━━━━━━━━━━━
"""
        response += "\n\n".join(user_list)
        response += f"\n\n━━━━━━━━━━━━━━━━━━━━\n✅ **Total:** {len(approved_users)}"
        keyboard = build_keyboard([
            ("🔄 Refresh", "refresh_userlist", ButtonStyle.PRIMARY),
            ("📊 Stats", "userlist_stats", ButtonStyle.PRIMARY),
            ("🏠 Home", "back_start", ButtonStyle.SUCCESS)
        ], row_width=2)
        await callback_query.edit_message_text(response, reply_markup=keyboard)
    elif data == "userlist_stats":
        total = len(approved_users)
        stats_msg = f"""
📊 **User Statistics**
━━━━━━━━━━━━━━━━━━━━
📋 **Total:** {total}
📈 **Status:** {'🟢 Active' if total > 0 else '🔴 Empty'}
━━━━━━━━━━━━━━━━━━━━
📊 **Progress**
{('█' * min(total, 10)) + ('░' * (10 - min(total, 10))) if total > 0 else '░░░░░░░░░░'}
⚡ **Usage:** {'Good' if total < 50 else 'Heavy' if total < 100 else 'Max'}
"""
        keyboard = build_keyboard([
            ("⬅️ Back", "back_userlist", ButtonStyle.PRIMARY)
        ], row_width=1)
        await callback_query.edit_message_text(stats_msg, reply_markup=keyboard)
    elif data == "back_userlist":
        if not approved_users:
            keyboard = build_keyboard([
                ("➕ Approve", "help_info", ButtonStyle.SUCCESS),
                ("🏠 Home", "back_start", ButtonStyle.PRIMARY)
            ], row_width=2)
            await callback_query.edit_message_text(
                "📭 **No users are approved**\n\nUse `/approve` to add",
                reply_markup=keyboard
            )
            return
        user_list = []
        for uid in approved_users:
            try:
                user = await client.get_users(uid)
                username = f"@{user.username}" if user.username else "No username"
                mention = user.mention
                user_list.append(f"• {mention}\n  🆔 `{uid}` | {username}")
            except Exception:
                user_list.append(f"• User `{uid}` (⚠️ could not fetch)")
        response = f"""
📋 **Approved Users**
━━━━━━━━━━━━━━━━━━━━
📊 **Total:** {len(approved_users)}
━━━━━━━━━━━━━━━━━━━━
"""
        response += "\n\n".join(user_list)
        response += f"\n\n━━━━━━━━━━━━━━━━━━━━\n✅ **Total:** {len(approved_users)}"
        keyboard = build_keyboard([
            ("🔄 Refresh", "refresh_userlist", ButtonStyle.PRIMARY),
            ("📊 Stats", "userlist_stats", ButtonStyle.PRIMARY),
            ("🏠 Home", "back_start", ButtonStyle.SUCCESS)
        ], row_width=2)
        await callback_query.edit_message_text(response, reply_markup=keyboard)
    elif data == "help_info":
        help_text = """
📖 **Help Menu**
━━━━━━━━━━━━━━━━━━━━
🎵 **Audio Controls**
/record - Start recording
/join <id> - Forward to chat
/rejoin - Reconnect all
/leave <id> - Stop forwarding
/leaveall - Stop all
/leaverecord - Leave source
/mute - Mute
/unmute - Unmute
━━━━━━━━━━━━━━━━━━━━
🎛️ **Effects** (no limits!)
/level <0-∞> - Volume
/bass <-∞..+∞> - Bass (60Hz lowshelf)
/mids <-∞..+∞> - Mids (1kHz peaking)
/treble <-∞..+∞> - Treble (8kHz highshelf)
/gain <0-∞> - Gain
/overdrive <0-∞> - Distortion/Gain
/echo <delay/decay/off> - Echo
/effects - Show effects
/reset - Reset all
━━━━━━━━━━━━━━━━━━━━
📊 **Utility**
/ping - Check bot
/stats - Bot stats
/status - System status
/list - Forward list
/id - Get chat ID
/panel - Control panel
━━━━━━━━━━━━━━━━━━━━
👤 **User Mgmt** (owner)
/approve - Add user
/disapprove - Remove
/userlist - List users
/setrecordgroup <id> - Change source
/restart - Restart bot
━━━━━━━━━━━━━━━━━━━━
🤖 **Multi Userbot** (owner)
/adduserbotsession <str> - Session se login
/adduserbot - Login new userbot (OTP)
/listuserbots - Show slots
/select all|none|1 2 3 - Choose active
/removeuserbot <slot> - Remove slot
━━━━━━━━━━━━━━━━━━━━
🛡️ **Anti-Stall** (audio kabhi ruke na)
/antistall - Status
/antistall on|off - Toggle
/antistall cycle <ms> - Mic off/on speed
/antistall rotate on|off - Target rotation
/refresh - Abhi sab re-arm
━━━━━━━━━━━━━━━━━━━━
🕶️ **Stealth / MicBlink**
/stealth - Status
/stealth on|off - Muted dikho, audio chale
"""
        keyboard = build_keyboard([
            ("🏠 Home", "back_start", ButtonStyle.SUCCESS)
        ], row_width=1)
        await callback_query.edit_message_text(
            help_text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard
        )
    elif data == "back_start":
        user = callback_query.from_user
        first_name = escape_markdown(user.first_name or "User")
        last_name = escape_markdown(user.last_name or "")
        username = f"@{user.username}" if user.username else ""
        welcome_text = f"""
✨ **Welcome to Audio Forwarder** ✨
━━━━━━━━━━━━━━━━━━━━
👋 **Hello, {first_name}!**
{last_name}
{username}
━━━━━━━━━━━━━━━━━━━━
🎵 **Real-time Audio Forwarding**
📊 **System:** ██████████ 100% ✅
⚡ **Features:**
• Real-time forwarding
• Advanced effects
• Volume control
• Multi-chat forwarding
• Bass/Treble boost
• Unlimited echo
• Distortion/Gain effect
━━━━━━━━━━━━━━━━━━━━
📖 **Use /help for commands**
"""
        keyboard = build_keyboard([
            ("👤 Owner", "owner", ButtonStyle.PRIMARY),
            ("📖 Help", "help_info", ButtonStyle.PRIMARY)
        ], row_width=2)
        try:
            photos = []
            async for photo in client.get_chat_photos(user.id, limit=1):
                photos.append(photo)
            if photos:
                photo = photos[0]
                await callback_query.edit_message_media(
                    media=photo.file_id,
                    caption=welcome_text,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=keyboard
                )
            else:
                await callback_query.edit_message_text(
                    welcome_text,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=keyboard
                )
        except Exception as e:
            logger.error(f"Back_start error: {e}")
            if "MESSAGE_NOT_MODIFIED" not in str(e):
                try:
                    await callback_query.edit_message_text(
                        welcome_text,
                        parse_mode=ParseMode.MARKDOWN,
                        reply_markup=keyboard
                    )
                except Exception:
                    pass
    elif data == "owner":
        keyboard = build_keyboard([
            ("🏠 Home", "back_start", ButtonStyle.SUCCESS)
        ], row_width=1)
        await callback_query.edit_message_text(
            "👤 **Owner**\n\n"
            "📖 @RAJAJIBOLOJI\n"
            "📱 [Telegram](t.me/RAJAJIBOLOJI)",
            reply_markup=keyboard,
            disable_web_page_preview=True
        )

# ===== START COMMAND =====

@bot_app.on_message(pyro_filters.command("start"))
async def cmd_start(client, message):
    user_id = message.from_user.id if message.from_user else None
    if user_id != OWNER_ID and user_id not in approved_users:
        logger.info(f"Unauthorized /start from {user_id}")
        return
    user = message.from_user
    first_name = escape_markdown(user.first_name or "User")
    last_name = escape_markdown(user.last_name or "")
    username = f"@{user.username}" if user.username else ""
    welcome_text = f"""
✨ **Welcome to Audio Forwarder** ✨
━━━━━━━━━━━━━━━━━━━━
👋 **Hello, {first_name}!**
{last_name}
{username}
━━━━━━━━━━━━━━━━━━━━
🎵 **Real-time Audio Forwarding**
📊 **System:** ██████████ 100% ✅
⚡ **Features:**
• Real-time forwarding
• Advanced effects
• Volume control
• Multi-chat forwarding
• Bass/Treble boost
• Unlimited echo
• Distortion/Gain effect
━━━━━━━━━━━━━━━━━━━━
📖 **Use /help for commands**
"""
    keyboard = build_keyboard([
        ("👤 Owner", "owner", ButtonStyle.PRIMARY),
        ("📖 Help", "help_info", ButtonStyle.PRIMARY)
    ], row_width=2)
    try:
        photos = []
        async for photo in client.get_chat_photos(user.id, limit=1):
            photos.append(photo)
        if photos:
            photo = photos[0]
            await message.reply_photo(
                photo=photo.file_id,
                caption=welcome_text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=keyboard
            )
            return
    except Exception as e:
        logger.debug(f"Could not get profile photo: {e}")
    await message.reply(
        welcome_text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=keyboard
    )

# ===== HELP COMMAND =====

@bot_app.on_message(pyro_filters.command("help") & authorized_only())
async def cmd_help(client, message):
    help_text = """
📖 **Help Menu**
━━━━━━━━━━━━━━━━━━━━
🎵 **Audio Controls**
/record - Start recording
/join <id> - Forward to chat
/rejoin - Reconnect all
/leave <id> - Stop forwarding
/leaveall - Stop all
/leaverecord - Leave source
/mute - Mute
/unmute - Unmute
━━━━━━━━━━━━━━━━━━━━
🎛️ **Effects** (no limits!)
/level <0-∞> - Volume
/bass <-∞..+∞> - Bass (60Hz lowshelf)
/mids <-∞..+∞> - Mids (1kHz peaking)
/treble <-∞..+∞> - Treble (8kHz highshelf)
/gain <0-∞> - Gain
/overdrive <0-∞> - Distortion/Gain
/echo <delay/decay/off> - Echo
/effects - Show effects
/reset - Reset all
━━━━━━━━━━━━━━━━━━━━
📊 **Utility**
/ping - Check bot
/stats - Bot stats
/status - System status
/list - Forward list
/id - Get chat ID
/panel - Control panel
━━━━━━━━━━━━━━━━━━━━
👤 **User Mgmt** (owner)
/approve - Add user
/disapprove - Remove
/userlist - List users
/setrecordgroup <id> - Change source
/restart - Restart bot
━━━━━━━━━━━━━━━━━━━━
🤖 **Multi Userbot** (owner)
/adduserbotsession <str> - Session se login
/adduserbot - Login new userbot (OTP)
/listuserbots - Show slots
/select all|none|1 2 3 - Choose active
/removeuserbot <slot> - Remove slot
━━━━━━━━━━━━━━━━━━━━
🛡️ **Anti-Stall** (audio kabhi ruke na)
/antistall - Status
/antistall on|off - Toggle
/antistall cycle <ms> - Mic off/on speed
/antistall rotate on|off - Target rotation
/refresh - Abhi sab re-arm
━━━━━━━━━━━━━━━━━━━━
🕶️ **Stealth / MicBlink**
/stealth - Status
/stealth on|off - Muted dikho, audio chale
"""
    keyboard = build_keyboard([
        ("🏠 Home", "back_start", ButtonStyle.SUCCESS),
        ("👤 Owner", "owner", ButtonStyle.PRIMARY)
    ], row_width=2)
    await message.reply(
        help_text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=keyboard
    )

# ===== UTILITY COMMANDS =====

@bot_app.on_message(pyro_filters.command("id") & pyro_filters.user(OWNER_ID))
async def cmd_id(client, message):
    chat_type = "Group" if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) else "Private"
    id_msg = f"""
🆔 **Chat Information**

━━━━━━━━━━━━━━━━━━━━
🆔 **Chat ID:** `{message.chat.id}`
📊 **Type:** {chat_type}
📛 **Title:** {message.chat.title or 'Private Chat'}
━━━━━━━━━━━━━━━━━━━━

✅ **Copy this ID for use in commands**
"""
    await message.reply(id_msg)

@bot_app.on_message(pyro_filters.command("ping") & authorized_only())
async def cmd_ping(client, message):
    start = time.time()
    msg = await message.reply("🏓 Pinging...")
    end = time.time()
    ping = round((end - start) * 1000)
    await msg.edit_text(
        f"🏓 **Pong!**\n\n"
        f"⏱️ **Ping:** `{ping}ms`\n"
        f"⏳ **Uptime:** `{get_uptime()}`"
    )

@bot_app.on_message(pyro_filters.command("stats") & pyro_filters.user(OWNER_ID))
async def cmd_stats(client, message):
    stats_msg = f"""
📊 **Bot Statistics**

━━━━━━━━━━━━━━━━━━━━
⏳ **Uptime:** `{get_uptime()}`
📋 **Approved Users:** {len(approved_users)}
🔗 **Active Forwards:** {len(forward_chats)}
📡 **Source:** `{RECORD_SOURCE}`
🔇 **Audio:** {'🔇 Muted' if is_muted else '🔊 Live'}
🎵 **Recording:** {'🟢 On' if is_recording else '🔴 Off'}
━━━━━━━━━━━━━━━━━━━━

🎛️ **Active Effects**
• Volume: `{audio_config['volume']}%`
• Bass: `{audio_config['bass']}`
• Treble: `{audio_config['treble']}`
• Gain: `{audio_config['gain']}`
• Overdrive: `{audio_config['overdrive']}`
• Echo Delay: `{audio_config['echo_delay']}ms`
• Echo Decay: `{audio_config['echo_decay']}`
"""
    await message.reply(stats_msg)

# ===== AUDIO CONTROLS =====

@bot_app.on_message(pyro_filters.command("record") & authorized_only())
async def cmd_record(client, message):
    global is_recording
    ensure_watchdog()
    if is_recording:
        await message.reply(
            "⚠️ **Already recording!**\n\n"
            f"📡 **Source:** `{RECORD_SOURCE}`\n"
            f"🔗 **Forwarding:** {len(forward_chats)} chats"
        )
        return
    try:
        status_msg = await message.reply(
            "🔄 **Starting recording...**\n\n"
            "📡 Connecting to source..."
        )
        success, error = await join_call_safe(RECORD_SOURCE)
        if success:
            await call_py.record(RECORD_SOURCE, RecordStream(True, AUDIO_PARAMETERS))
            is_recording = True
            record_msg = f"""
✅ **Recording started successfully!**

━━━━━━━━━━━━━━━━━━━━
📡 **Source:** `{RECORD_SOURCE}`
🔗 **Forwarding:** {len(forward_chats)} chats
📊 **Status:** 🟢 Live
━━━━━━━━━━━━━━━━━━━━

🎵 **Audio is now flowing!**
"""
            await status_msg.edit_text(record_msg)
            logger.info("Recording started")
        else:
            await status_msg.edit_text(
                f"❌ **Failed to start recording!**\n\n"
                f"⚠️ **Error:** `{error}`\n\n"
                f"💡 Make sure chat is active"
            )
    except Exception as e:
        await message.reply(f"❌ **Error occurred!**\n\n⚠️ `{str(e)}`")

@bot_app.on_message(pyro_filters.command("join") & authorized_only())
async def cmd_join(client, message):
    ensure_watchdog()
    parts = message.text.split()
    if len(parts) < 2:
        sel = get_selected_userbots()
        sel_names = ", ".join(f"userbot{s}" for s, _ in sel) if sel else "none"
        join_help = f"""
❌ **Usage:** `/join <chat_id>`

━━━━━━━━━━━━━━━━━━━━
📖 **Example:**
`/join -1003929100976`

🎯 **Selected userbots:** {sel_names}
(Main userbot + selected extra slots will all join)

💡 Use `/select all` or `/select 1 2` first
━━━━━━━━━━━━━━━━━━━━
"""
        await message.reply(join_help)
        return
    chat_id_str = re.sub(r'[^\d-]', '', parts[1])
    try:
        chat_id = int(chat_id_str)
        if chat_id == RECORD_SOURCE:
            await message.reply(
                "⚠️ **Cannot forward to source chat!**\n\n"
                f"📡 **Source:** `{RECORD_SOURCE}`"
            )
            return

        status_msg = await message.reply(
            f"🔄 **Connecting to `{chat_id}`...**\n\n"
            "📡 Main + selected userbots joining..."
        )

        results = []

        # 1) Main userbot join
        if chat_id not in forward_chats:
            success, error = await join_call_safe(chat_id)
            if success:
                forward_chats.add(chat_id)
                results.append("✅ Main userbot")
            else:
                results.append(f"❌ Main: {error}")
        else:
            results.append("ℹ️ Main already joined")

        # 2) Selected extra userbots join (each with own client peer cache + unmute)
        for slot, ub in get_selected_userbots():
            ub_forwards = ub.get("forward_chats", set())
            if chat_id in ub_forwards:
                # re-activate stream anyway
                try:
                    await ub["call_py"].play(
                        chat_id,
                        MediaStream(ExternalMedia.AUDIO, AUDIO_PARAMETERS),
                    )
                    await _after_join_state(ub["call_py"], chat_id)
                except Exception:
                    pass
                results.append(f"ℹ️ userbot{slot} already joined (stream refreshed)")
                continue
            try:
                ok, err = await join_call_safe(
                    chat_id,
                    call_py_obj=ub["call_py"],
                    user_app_obj=ub["user_app"]
                )
                if ok:
                    ub_forwards.add(chat_id)
                    # hard-refresh outgoing external audio stream
                    try:
                        await ub["call_py"].play(
                            chat_id,
                            MediaStream(ExternalMedia.AUDIO, AUDIO_PARAMETERS),
                        )
                        await _after_join_state(ub["call_py"], chat_id)
                    except Exception as e2:
                        logger.warning(f"ub{slot} stream refresh: {e2}")
                    results.append(f"✅ userbot{slot} ({ub.get('name', '')})")
                else:
                    results.append(f"❌ userbot{slot}: {err}")
            except Exception as e:
                results.append(f"❌ userbot{slot}: {e}")

        # also refresh main stream
        if chat_id in forward_chats:
            try:
                await call_py.play(
                    chat_id,
                    MediaStream(ExternalMedia.AUDIO, AUDIO_PARAMETERS),
                )
                await _after_join_state(call_py, chat_id)
            except Exception:
                pass

        sel = get_selected_userbots()
        join_msg = f"""
✅ **Join complete!**

━━━━━━━━━━━━━━━━━━━━
🎯 **Target:** `{chat_id}`
🔗 **Main forwards:** {len(forward_chats)}
🤖 **Selected extras:** {len(sel)}
━━━━━━━━━━━━━━━━━━━━

{chr(10).join(results)}

🎵 **Same processed audio → ALL joined IDs in parallel**
⚡ Send is parallel (target skew < 30ms)
"""
        await status_msg.edit_text(join_msg)
        logger.info(f"Multi-join to {chat_id}: {results}")
    except ValueError:
        await message.reply(
            f"❌ **Invalid chat ID format!**\n\n"
            f"📖 **You entered:** `{parts[1]}`"
        )
    except Exception as e:
        await message.reply(f"❌ **Error occurred!**\n\n⚠️ `{str(e)}`")

# ===== REJOIN COMMAND =====

@bot_app.on_message(pyro_filters.command("rejoin") & authorized_only())
async def cmd_rejoin(client, message):
    global is_recording
    ensure_watchdog()
    status_msg = await message.reply(
        "🔄 **Reconnecting all chats...**\n\n"
        "📡 Disconnecting and reconnecting all connections..."
    )
    rejoin_results = {
        "source": {"status": "❌", "error": None},
        "forwards": {"total": 0, "success": 0, "failed": 0, "errors": []}
    }
    was_recording = is_recording
    source_chat = RECORD_SOURCE
    if was_recording:
        try:
            await call_py.leave_call(source_chat)
            logger.info(f"Left source {source_chat} for rejoin")
            await asyncio.sleep(1)
        except Exception as e:
            logger.warning(f"Could not leave source: {e}")
        try:
            success, error = await join_call_safe(source_chat)
            if success:
                await call_py.record(source_chat, RecordStream(True, AUDIO_PARAMETERS))
                is_recording = True
                rejoin_results["source"]["status"] = "✅"
                logger.info(f"Reconnected source {source_chat} successfully")
            else:
                is_recording = False
                rejoin_results["source"]["status"] = "❌"
                rejoin_results["source"]["error"] = error
                logger.error(f"Failed to reconnect source: {error}")
        except Exception as e:
            is_recording = False
            rejoin_results["source"]["status"] = "❌"
            rejoin_results["source"]["error"] = str(e)
            logger.error(f"Error reconnecting source: {e}")
    else:
        rejoin_results["source"]["status"] = "⏸️"
        rejoin_results["source"]["error"] = "Not recording"
    forward_list = list(forward_chats)
    rejoin_results["forwards"]["total"] = len(forward_list)
    if forward_list:
        for chat_id in forward_list:
            try:
                await call_py.leave_call(chat_id)
                logger.info(f"Left forward chat {chat_id} for rejoin")
            except Exception as e:
                logger.debug(f"Could not leave {chat_id}: {e}")
        await asyncio.sleep(1.5)
        for chat_id in forward_list:
            try:
                success, error = await join_call_safe(chat_id)
                if success:
                    rejoin_results["forwards"]["success"] += 1
                    logger.info(f"Reconnected forward chat {chat_id} successfully")
                else:
                    rejoin_results["forwards"]["failed"] += 1
                    rejoin_results["forwards"]["errors"].append(f"`{chat_id}`: {error[:50]}")
                    logger.error(f"Failed to reconnect {chat_id}: {error}")
                    forward_chats.discard(chat_id)
            except Exception as e:
                rejoin_results["forwards"]["failed"] += 1
                rejoin_results["forwards"]["errors"].append(f"`{chat_id}`: {str(e)[:50]}")
                forward_chats.discard(chat_id)
                logger.error(f"Error reconnecting {chat_id}: {e}")
    else:
        rejoin_results["forwards"]["status"] = "⏸️"
        rejoin_results["forwards"]["error"] = "No forward chats"
    response = f"""
🔄 **Reconnect Complete!**

━━━━━━━━━━━━━━━━━━━━
📡 **Source Chat:** `{source_chat}`
{'✅ Reconnected' if rejoin_results['source']['status'] == '✅' else '❌ Failed' if rejoin_results['source']['status'] == '❌' else '⏸️ Not active'}
"""
    if rejoin_results['source']['error']:
        response += f"⚠️ **Error:** `{rejoin_results['source']['error']}`\n"
    response += f"""
━━━━━━━━━━━━━━━━━━━━
🔗 **Forward Status:**
• **Total:** {rejoin_results['forwards']['total']}
• **✅ Success:** {rejoin_results['forwards']['success']}
• **❌ Failed:** {rejoin_results['forwards']['failed']}
"""
    if rejoin_results['forwards']['errors']:
        response += "\n⚠️ **Failed chats:**\n"
        for err in rejoin_results['forwards']['errors'][:5]:
            response += f"• {err}\n"
        if len(rejoin_results['forwards']['errors']) > 5:
            response += f"• ... and {len(rejoin_results['forwards']['errors'])-5} more\n"
    response += f"""
━━━━━━━━━━━━━━━━━━━━
📊 **Final Status:**
• **Recording:** {'🟢 Active' if is_recording else '🔴 Inactive'}
• **Forwarding:** {len(forward_chats)} chats
• **Audio:** {'🔇 Muted' if is_muted else '🔊 Live'}
━━━━━━━━━━━━━━━━━━━━

💡 **Note:** Failed chats were automatically removed from forwarding list
"""
    await status_msg.edit_text(response)
    logger.info(f"Reconnect completed: source={rejoin_results['source']['status']}, forwards={rejoin_results['forwards']['success']}/{rejoin_results['forwards']['total']}")

# ===== LEAVE COMMANDS =====

@bot_app.on_message(pyro_filters.command("leaverecord") & authorized_only())
async def cmd_leaverecord(client, message):
    global is_recording
    try:
        status_msg = await message.reply("🔄 **Leaving source chat...**")
        await call_py.leave_call(RECORD_SOURCE)
        is_recording = False
        leave_msg = f"""
✅ **Left source chat successfully!**

━━━━━━━━━━━━━━━━━━━━
📡 **Source:** `{RECORD_SOURCE}`
📊 **Status:** 🔴 Disconnected
🔗 **Active Forwarding:** {len(forward_chats)}
━━━━━━━━━━━━━━━━━━━━

🎵 **Recording has been stopped!**
"""
        await status_msg.edit_text(leave_msg)
        logger.info("Left record chat")
    except Exception as e:
        await message.reply(f"❌ **Error occurred!**\n\n⚠️ `{str(e)}`")

@bot_app.on_message(pyro_filters.command("leave") & authorized_only())
async def cmd_leave(client, message):
    parts = message.text.split()
    if len(parts) >= 2:
        chat_id_str = re.sub(r'[^\d-]', '', parts[1])
        try:
            chat_id = int(chat_id_str)
        except ValueError:
            await message.reply(f"❌ **Invalid chat ID:** `{parts[1]}`")
            return

        status_msg = await message.reply(f"🔄 **Leaving `{chat_id}` (all userbots)...**")
        results = []

        # Main
        if chat_id in forward_chats:
            try:
                await call_py.leave_call(chat_id)
                forward_chats.discard(chat_id)
                results.append("✅ Main left")
            except Exception as e:
                results.append(f"❌ Main: {e}")
        else:
            results.append("ℹ️ Main was not in this chat")

        # Extra userbots
        for slot, ub in list(extra_userbots.items()):
            ub_forwards = ub.get("forward_chats", set())
            if chat_id in ub_forwards:
                try:
                    await ub["call_py"].leave_call(chat_id)
                    ub_forwards.discard(chat_id)
                    results.append(f"✅ userbot{slot} left")
                except Exception as e:
                    results.append(f"❌ userbot{slot}: {e}")

        await status_msg.edit_text(
            f"✅ **Leave complete for `{chat_id}`**\n\n" + "\n".join(results)
        )
        logger.info(f"Left chat {chat_id} from all userbots")
    else:
        # Leave ALL chats from main + all extra userbots
        status_msg = await message.reply("🔄 **Leaving all chats from all userbots...**")
        left_count = 0
        for cid in list(forward_chats):
            try:
                await call_py.leave_call(cid)
                left_count += 1
            except Exception:
                pass
        forward_chats.clear()

        for slot, ub in list(extra_userbots.items()):
            for cid in list(ub.get("forward_chats", set())):
                try:
                    await ub["call_py"].leave_call(cid)
                    left_count += 1
                except Exception:
                    pass
            ub["forward_chats"].clear()

        await status_msg.edit_text(
            f"✅ **Left all chats!**\n\n"
            f"🔗 Cleared from main + {len(extra_userbots)} extra userbot(s)\n"
            f"📡 Source: {'🟢 Active' if is_recording else '🔴 Inactive'}"
        )

@bot_app.on_message(pyro_filters.command("leaveall") & authorized_only())
async def cmd_leaveall(client, message):
    global is_recording
    total_forward = len(forward_chats)
    status_msg = await message.reply(
        "🔄 **Disconnecting all chats (main + extra userbots)...**"
    )
    try:
        await call_py.leave_call(RECORD_SOURCE)
        is_recording = False
    except Exception:
        pass
    left_count = 0
    for cid in list(forward_chats):
        try:
            await call_py.leave_call(cid)
            left_count += 1
        except Exception:
            pass
    forward_chats.clear()

    for slot, ub in list(extra_userbots.items()):
        for cid in list(ub.get("forward_chats", set())):
            try:
                await ub["call_py"].leave_call(cid)
                left_count += 1
            except Exception:
                pass
        ub["forward_chats"].clear()

    leaveall_msg = f"""
✅ **All chats disconnected!**

━━━━━━━━━━━━━━━━━━━━
📡 **Source:** ✅ Left
🔗 **Left:** {left_count} connections
🤖 **Extra userbots cleared:** {len(extra_userbots)}
📊 **Status:** 🔴 All disconnected
━━━━━━━━━━━━━━━━━━━━
"""
    await status_msg.edit_text(leaveall_msg)
    logger.info("Left all chats from all userbots")

# ===== MUTE/UNMUTE COMMANDS =====

@bot_app.on_message(pyro_filters.command("mute") & authorized_only())
async def cmd_mute(client, message):
    global is_muted
    if is_muted:
        await message.reply(
            "🔇 **Already muted!**\n\n"
            f"🔗 **Active Forwarding:** {len(forward_chats)}\n"
            "💡 Use `/unmute` to resume"
        )
        return
    is_muted = True
    mute_msg = f"""
🔇 **Audio muted successfully!**

━━━━━━━━━━━━━━━━━━━━
📊 **Status:** 🔇 Muted
🔗 **Active Forwarding:** {len(forward_chats)}
📡 **Source:** {'🟢 Active' if is_recording else '🔴 Inactive'}
━━━━━━━━━━━━━━━━━━━━

🔊 **No audio is being forwarded right now!**
"""
    await message.reply(mute_msg)
    logger.info("Audio muted")

@bot_app.on_message(pyro_filters.command("unmute") & authorized_only())
async def cmd_unmute(client, message):
    global is_muted
    if not is_muted:
        await message.reply(
            "🔊 **Not muted!**\n\n"
            f"🔗 **Active Forwarding:** {len(forward_chats)}\n"
            "💡 Audio is already flowing"
        )
        return
    is_muted = False
    unmute_msg = f"""
🔊 **Audio unmuted successfully!**

━━━━━━━━━━━━━━━━━━━━
📊 **Status:** 🟢 Live
🔗 **Active Forwarding:** {len(forward_chats)}
📡 **Source:** {'🟢 Active' if is_recording else '🔴 Inactive'}
━━━━━━━━━━━━━━━━━━━━

🎵 **Audio is now flowing to all chats!**
"""
    await message.reply(unmute_msg)
    logger.info("Audio unmuted")

# ===== EFFECTS COMMANDS =====

@bot_app.on_message(pyro_filters.command("level") & authorized_only())
async def cmd_level_unlimited(client, message):
    parts = message.text.split()
    current = audio_config['volume']
    if len(parts) < 2:
        bar = create_progress_bar(min(current, 200), 200)
        await message.reply(
            f"🔊 **Volume Control**\n\n"
            f"📊 **Current:** `{current}%`\n"
            f"📈 {bar} `{min(current, 200)}%`\n"
            f"📊 **Status:** {get_effect_status(min(current, 200), 200)}\n\n"
            f"💡 **Usage:** `/level <0-∞>`\n"
            f"⚠️ **NO LIMIT!** Set any value!"
        )
        return
    try:
        level = int(parts[1])
        # NO LIMIT - but clamp for safety display
        audio_config['volume'] = max(0, level)
        save_state()
        bar = create_progress_bar(min(abs(level), 200), 200)
        await message.reply(
            f"✅ **Volume updated!**\n\n"
            f"📊 **New:** `{level}%`\n"
            f"📈 {bar} `{min(abs(level), 200)}%`\n"
            f"📊 **Status:** {'🔴 EXTREME' if abs(level) > 200 else get_effect_status(abs(level), 200)}\n\n"
            f"⚠️ **NO LIMIT!**"
        )
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[1]}`")

@bot_app.on_message(pyro_filters.command("bass") & authorized_only())
async def cmd_bass_unlimited(client, message):
    parts = message.text.split()
    current = audio_config['bass']
    if len(parts) < 2:
        bar = create_progress_bar(min(abs(current), 60), 60)
        await message.reply(
            f"🎸 **Bass (Lowshelf 60Hz)**\n\n"
            f"📊 **Current:** `{current}` dB\n"
            f"📈 {bar} `{min(abs(current), 60)}/∞`\n"
            f"💡 **Usage:** `/bass <-∞ to +∞>`\n"
            f"⚠️ **NO LIMIT!** (same style as HTML amplifier)"
        )
        return
    try:
        level = int(parts[1])
        audio_config['bass'] = level   # unlimited, can be negative
        save_state()
        bar = create_progress_bar(min(abs(level), 60), 60)
        await message.reply(
            f"✅ **Bass updated!**\n\n"
            f"📊 **New:** `{level}` dB\n"
            f"📈 {bar}\n"
            f"⚠️ **NO LIMIT!**"
        )
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[1]}`")

@bot_app.on_message(pyro_filters.command("treble") & authorized_only())
async def cmd_treble_unlimited(client, message):
    parts = message.text.split()
    current = audio_config['treble']
    if len(parts) < 2:
        bar = create_progress_bar(min(abs(current), 60), 60)
        await message.reply(
            f"🎵 **Treble (Highshelf 8kHz)**\n\n"
            f"📊 **Current:** `{current}` dB\n"
            f"📈 {bar} `{min(abs(current), 60)}/∞`\n"
            f"💡 **Usage:** `/treble <-∞ to +∞>`\n"
            f"⚠️ **NO LIMIT!** (same style as HTML amplifier)"
        )
        return
    try:
        level = int(parts[1])
        audio_config['treble'] = level   # unlimited, can be negative
        save_state()
        bar = create_progress_bar(min(abs(level), 60), 60)
        await message.reply(
            f"✅ **Treble updated!**\n\n"
            f"📊 **New:** `{level}` dB\n"
            f"📈 {bar}\n"
            f"⚠️ **NO LIMIT!**"
        )
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[1]}`")

@bot_app.on_message(pyro_filters.command("mids") & authorized_only())
async def cmd_mids(client, message):
    """Mids = peaking @ 1kHz Q=1 (exactly same as HTML amplifier)"""
    parts = message.text.split()
    current = audio_config.get('mids', 0)
    if len(parts) < 2:
        bar = create_progress_bar(min(abs(current), 12), 12)
        await message.reply(
            f"🎛️ **Mids (Peaking 1kHz)**\n\n"
            f"📊 **Current:** `{current}` dB\n"
            f"📈 {bar}\n"
            f"💡 **Usage:** `/mids <-∞ to +∞>`\n"
            f"📌 Same processing as HTML amplifier (1kHz, Q=1)\n"
            f"⚠️ **NO LIMIT!**"
        )
        return
    try:
        level = int(parts[1])
        audio_config['mids'] = level
        save_state()
        bar = create_progress_bar(min(abs(level), 12), 12)
        await message.reply(
            f"✅ **Mids updated!**\n\n"
            f"📊 **New:** `{level}` dB @ 1kHz\n"
            f"📈 {bar}\n"
            f"⚠️ **NO LIMIT!** (HTML-style peaking filter)"
        )
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[1]}`")

@bot_app.on_message(pyro_filters.command("gain") & authorized_only())
async def cmd_gain_unlimited(client, message):
    parts = message.text.split()
    current = audio_config['gain']
    if len(parts) < 2:
        bar = create_progress_bar(min(current, 60), 60)
        await message.reply(
            f"📈 **Gain Control**\n\n"
            f"📊 **Current:** `{current}`\n"
            f"📈 {bar} `{min(current, 60)}/∞`\n"
            f"📊 **Status:** {get_effect_status(min(current, 60), 60)}\n\n"
            f"💡 **Usage:** `/gain <0-∞>`\n"
            f"⚠️ **NO LIMIT!** Set any value!"
        )
        return
    try:
        level = int(parts[1])
        # NO LIMIT
        audio_config['gain'] = max(0, level)
        save_state()
        bar = create_progress_bar(min(abs(level), 60), 60)
        await message.reply(
            f"✅ **Gain updated!**\n\n"
            f"📊 **New:** `{level}`\n"
            f"📈 {bar} `{min(abs(level), 60)}/∞`\n"
            f"📊 **Status:** {'🔴 EXTREME' if abs(level) > 60 else get_effect_status(abs(level), 60)}\n\n"
            f"⚠️ **NO LIMIT!**"
        )
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[1]}`")

# ===== NEW: OVERDRIVE COMMAND =====

@bot_app.on_message(pyro_filters.command("overdrive") & authorized_only())
async def cmd_overdrive(client, message):
    parts = message.text.split()
    current = audio_config.get('overdrive', 0)
    gain = audio_config.get('overdrive_gain', 1.0)
    tone = audio_config.get('overdrive_tone', 0.5)
    
    if len(parts) < 2:
        bar = create_progress_bar(min(current, 100), 100)
        await message.reply(
            f"🔥 **Overdrive/Distortion**\n\n"
            f"📊 **Current:** `{current}/100`\n"
            f"📈 {bar} `{current}/100`\n"
            f"📊 **Gain:** `{gain}x` | **Tone:** `{tone}`\n\n"
            f"💡 **Usage:**\n"
            f"`/overdrive <0-100>` - Set drive level\n"
            f"`/overdrive gain <1.0-10.0>` - Set gain\n"
            f"`/overdrive tone <0.0-1.0>` - Set tone\n"
            f"`/overdrive off` - Disable\n\n"
            f"⚠️ **NO LIMIT!** Set any value!"
        )
        return
    
    action = parts[1].lower()
    
    if action == "off":
        audio_config['overdrive'] = 0
        save_state()
        await message.reply("🔇 **Overdrive disabled!**")
        return
    
    if len(parts) < 3:
        await message.reply(f"❌ **Usage:** `/overdrive {action} <value>`")
        return
    
    try:
        value = float(parts[2])
        
        if action == "gain":
            audio_config['overdrive_gain'] = max(0.5, min(10.0, value))
            save_state()
            await message.reply(f"✅ **Overdrive gain set to:** `{audio_config['overdrive_gain']}x`")
        elif action == "tone":
            audio_config['overdrive_tone'] = max(0.0, min(1.0, value))
            save_state()
            await message.reply(f"✅ **Overdrive tone set to:** `{audio_config['overdrive_tone']}`")
        else:
            value = int(value)
            audio_config['overdrive'] = max(0, value)
            save_state()
            bar = create_progress_bar(min(value, 100), 100)
            await message.reply(
                f"✅ **Overdrive updated!**\n\n"
                f"📊 **New:** `{value}/100`\n"
                f"📈 {bar} `{value}/100`\n"
                f"📊 **Status:** {'🔴 EXTREME' if value > 80 else '🟠 STRONG' if value > 50 else '🟡 MEDIUM' if value > 20 else '🟢 LIGHT'}\n\n"
                f"⚠️ **NO LIMIT!**"
            )
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[2]}`")

# ===== ECHO COMMANDS (UNLIMITED) =====

@bot_app.on_message(pyro_filters.command("echo") & authorized_only())
async def cmd_echo(client, message):
    parts = message.text.split()
    current_delay = audio_config.get('echo_delay', 70)
    current_decay = audio_config.get('echo_decay', 0.32)
    
    if len(parts) < 2:
        await message.reply(
            f"🎵 **Echo Controls**\n\n"
            f"📊 **Current Settings:**\n"
            f"• **Delay:** `{current_delay}ms`\n"
            f"• **Decay:** `{current_decay}`\n\n"
            f"💡 **Usage:**\n"
            f"`/echo delay <1-5000>` - Set delay in ms\n"
            f"`/echo decay <0.01-5.0>` - Set decay strength\n"
            f"`/echo off` - Disable echo completely\n\n"
            f"⚠️ **NO LIMITS!** You can set any value!"
        )
        return
    
    action = parts[1].lower()
    
    if action == "off":
        audio_config['echo_delay'] = 0
        audio_config['echo_decay'] = 0
        save_state()
        await message.reply("🔇 **Echo disabled!**")
        return
    
    if len(parts) < 3:
        await message.reply(f"❌ **Usage:** `/echo {action} <value>`")
        return
    
    try:
        value = float(parts[2])
        
        if action == "delay":
            # NO LIMIT! But safe minimum to avoid crash
            value = max(1, value)
            audio_config['echo_delay'] = value
            await message.reply(f"✅ **Echo delay set to:** `{value}ms`\n\n⚠️ NO LIMITS!")
            
        elif action == "decay":
            # NO LIMIT! But safe minimum to avoid zero
            value = max(0.01, value)
            audio_config['echo_decay'] = value
            await message.reply(f"✅ **Echo decay set to:** `{value}`\n\n⚠️ NO LIMITS!")
            
        else:
            await message.reply(f"❌ **Unknown echo option:** `{action}`\n\nUse: `delay`, `decay`, or `off`")
            return
            
        save_state()
        
    except ValueError:
        await message.reply(f"❌ **Invalid value:** `{parts[2]}`")

@bot_app.on_message(pyro_filters.command("effects") & authorized_only())
async def cmd_effects(client, message):
    config = audio_config
    scipy_status = "✅ Advanced available" if SCIPY_AVAILABLE else "❌ Basic only"
    vol_bar = create_progress_bar(min(config['volume'], 200), 200)
    bass_bar = create_progress_bar(min(abs(config.get('bass', 0)), 60), 60)
    mids_bar = create_progress_bar(min(abs(config.get('mids', 0)), 12), 12)
    treble_bar = create_progress_bar(min(abs(config.get('treble', 0)), 60), 60)
    gain_bar = create_progress_bar(min(config['gain'], 60), 60)
    od_bar = create_progress_bar(min(config.get('overdrive', 0), 100), 100)
    effects_msg = f"""
🎛️ **Audio Effects Dashboard** (Aggressive / No Limiter)

━━━━━━━━━━━━━━━━━━━━
🔊 **Volume:** `{config['volume']}%`
{vol_bar}

🎸 **Bass (60Hz lowshelf):** `{config.get('bass', 0)}` dB
{bass_bar}

🎛️ **Mids (1kHz peaking):** `{config.get('mids', 0)}` dB
{mids_bar}

🎵 **Treble (8kHz highshelf):** `{config.get('treble', 0)}` dB
{treble_bar}

📈 **Gain:** `{config['gain']}/∞`
{gain_bar}

🔥 **Overdrive:** `{config.get('overdrive', 0)}/100`
{od_bar}
• Gain: `{config.get('overdrive_gain', 1.0)}x` | Tone: `{config.get('overdrive_tone', 0.5)}`

🔄 **Echo:**
• Delay: `{config['echo_delay']}ms`
• Decay: `{config['echo_decay']}`

━━━━━━━━━━━━━━━━━━━━
⚙️ **Features**
• Compressor: ❌ Removed
• Limiter: ❌ Removed
• Highpass: {'✅' if config.get('highpass') else '❌'}
• Lowpass: {'✅' if config.get('lowpass') else '❌'}

🔬 **Engine:** {scipy_status}
"""
    await message.reply(effects_msg)

@bot_app.on_message(pyro_filters.command("reset") & authorized_only())
async def cmd_reset(client, message):
    global audio_config
    old_config = audio_config.copy()
    audio_config = {
        'volume': 100,
        'bass': 0,
        'mids': 0,
        'treble': 0,
        'gain': 0,
        'highpass': False,
        'lowpass': False,
        'echo_delay': 70,
        'echo_decay': 0.32,
        'freq_shift': 0.0,
        'pre_gain': 1.0,
        'overdrive': 0,
        'overdrive_gain': 1.0,
        'overdrive_tone': 0.5,
        'reverb_room': 0,
        'reverb_damp': 0.5,
        'stereo_width': 0,
    }
    # Clear filter cache
    _filter_cache.clear()
    save_state()
    reset_msg = f"""
✅ **All audio effects reset!**

━━━━━━━━━━━━━━━━━━━━
🔊 **Volume:** `{old_config['volume']}%` → `{audio_config['volume']}%` ✅
🎸 **Bass:** `{old_config.get('bass', 0)}` → `{audio_config['bass']}` ✅
🎛️ **Mids:** `{old_config.get('mids', 0)}` → `{audio_config['mids']}` ✅
🎵 **Treble:** `{old_config.get('treble', 0)}` → `{audio_config['treble']}` ✅
📈 **Gain:** `{old_config['gain']}` → `{audio_config['gain']}` ✅
🔥 **Overdrive:** `{old_config.get('overdrive', 0)}` → `{audio_config['overdrive']}` ✅
🔄 **Echo:** `{old_config['echo_delay']}ms` → `{audio_config['echo_delay']}ms` ✅
━━━━━━━━━━━━━━━━━━━━

📊 **Status:** 🟢 Factory restored
🎯 **Effects:** All cleared
"""
    await message.reply(reset_msg)
    logger.info("Audio effects reset to factory")

# ===== STATUS, LIST, PANEL COMMANDS =====

@bot_app.on_message(pyro_filters.command("status") & authorized_only())
async def cmd_status(client, message):
    recording_status = "🟢 Active" if is_recording else "🔴 Inactive"
    audio_status = "🔇 Muted" if is_muted else "🔊 Live"
    forward_count = len(forward_chats)
    forward_list = ""
    if forward_chats:
        forward_list = "\n".join(f"• `{c}`" for c in list(forward_chats)[:10])
        if len(forward_chats) > 10:
            forward_list += f"\n• ... and {len(forward_chats)-10} more"
    else:
        forward_list = "• None"
    status_msg = f"""
📊 **Bot Status Dashboard**

━━━━━━━━━━━━━━━━━━━━
🔴 **Recording:** {recording_status}
📡 **Source:** `{RECORD_SOURCE}`
🔊 **Audio:** {audio_status}
🔗 **Forwarding:** {forward_count} chats
⏳ **Uptime:** `{get_uptime()}`
━━━━━━━━━━━━━━━━━━━━

🔗 **Active Forwarding:**
{forward_list}

━━━━━━━━━━━━━━━━━━━━
🎛️ **Active Effects:**
• Volume: `{audio_config['volume']}%`
• Bass: `{audio_config['bass']}`
• Treble: `{audio_config['treble']}`
• Gain: `{audio_config['gain']}`
• Overdrive: `{audio_config.get('overdrive', 0)}`
• Echo: `{audio_config['echo_delay']}ms @ {audio_config['echo_decay']}`

📊 **System:** {'🟢 Stable' if is_recording else '🟡 Standby'}
"""
    await message.reply(status_msg)

@bot_app.on_message(pyro_filters.command("list") & authorized_only())
async def cmd_list(client, message):
    if not forward_chats:
        await message.reply(
            "📭 **No active forwarding**\n\n"
            "💡 Use `/join <chat_id>` to start\n"
            "📖 Example: `/join -1003929100976`"
        )
        return
    chat_list = []
    for idx, cid in enumerate(forward_chats, 1):
        chat_list.append(f"`{idx}.` `{cid}`")
    list_msg = f"""
🔗 **Forwarding Chats List**

━━━━━━━━━━━━━━━━━━━━
📊 **Total:** {len(forward_chats)} chats
━━━━━━━━━━━━━━━━━━━━

{chr(10).join(chat_list)}

━━━━━━━━━━━━━━━━━━━━
💡 **Tips:**
• Use `/leave <id>` to remove a chat
• Use `/leaveall` to remove all
"""
    await message.reply(list_msg)

# ===== PANEL COMMAND =====

@bot_app.on_message(pyro_filters.command("panel") & authorized_only())
async def cmd_panel(client, message):
    recording_status = "🟢 Active" if is_recording else "🔴 Inactive"
    audio_status = "🔇 Muted" if is_muted else "🔊 Live"
    forward_count = len(forward_chats)
    uptime = get_uptime()
    vol_bar = create_progress_bar(min(audio_config['volume'], 200), 200)
    bass_bar = create_progress_bar(min(audio_config['bass'], 60), 60)
    treble_bar = create_progress_bar(min(audio_config['treble'], 60), 60)
    gain_bar = create_progress_bar(min(audio_config['gain'], 60), 60)
    od_bar = create_progress_bar(min(audio_config.get('overdrive', 0), 100), 100)
    panel_text = f"""
🎛️ **Control Panel**

━━━━━━━━━━━━━━━━━━━━
📊 **System Status**
• **Recording:** {recording_status}
• **Audio:** {audio_status}
• **Forwarding:** {forward_count} chats
• **Uptime:** {uptime}
• **Source:** `{RECORD_SOURCE}`

━━━━━━━━━━━━━━━━━━━━
🎵 **Audio Effects**
• **Volume:** `{audio_config['volume']}%` {vol_bar}
• **Bass:** `{audio_config['bass']}/∞` {bass_bar}
• **Treble:** `{audio_config['treble']}/∞` {treble_bar}
• **Gain:** `{audio_config['gain']}/∞` {gain_bar}
• **Overdrive:** `{audio_config.get('overdrive', 0)}/100` {od_bar}
• **Echo:** `{audio_config['echo_delay']}ms @ {audio_config['echo_decay']}`

━━━━━━━━━━━━━━━━━━━━
📖 **Use buttons below to control**
"""
    keyboard = build_keyboard([
        ("🔇 Mute", "panel_mute", ButtonStyle.DANGER),
        ("🔊 Unmute", "panel_unmute", ButtonStyle.SUCCESS),
        ("🔉 Volume -", "panel_vol_down", ButtonStyle.PRIMARY),
        ("🔊 Volume +", "panel_vol_up", ButtonStyle.PRIMARY),
        ("⬅️ Bass -", "panel_bass_down", ButtonStyle.PRIMARY),
        ("➡️ Bass +", "panel_bass_up", ButtonStyle.PRIMARY),
        ("⬅️ Treble -", "panel_treble_down", ButtonStyle.PRIMARY),
        ("➡️ Treble +", "panel_treble_up", ButtonStyle.PRIMARY),
        ("⬅️ Gain -", "panel_gain_down", ButtonStyle.PRIMARY),
        ("➡️ Gain +", "panel_gain_up", ButtonStyle.PRIMARY),
        ("🔥 Overdrive -", "panel_od_down", ButtonStyle.PRIMARY),
        ("🔥 Overdrive +", "panel_od_up", ButtonStyle.PRIMARY),
        ("🔄 Reset", "panel_reset", ButtonStyle.DANGER),
        ("📋 List", "panel_list", ButtonStyle.PRIMARY),
        ("❌ Close", "panel_close", ButtonStyle.DANGER),
    ], row_width=2)
    await message.reply(
        panel_text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=keyboard
    )

# ==================== PANEL CALLBACK HANDLERS ====================

@bot_app.on_callback_query(pyro_filters.regex(r"^panel_"))
async def panel_callbacks(client, callback_query: CallbackQuery):
    global is_muted, audio_config
    data = callback_query.data
    user_id = callback_query.from_user.id
    if user_id != OWNER_ID and user_id not in approved_users:
        await callback_query.answer("⛔ Unauthorized!", show_alert=True)
        return
    await callback_query.answer()
    if data == "panel_mute":
        if is_muted:
            await callback_query.answer("🔇 Already muted!", show_alert=True)
            return
        is_muted = True
        await callback_query.answer("🔇 Audio muted!", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_unmute":
        if not is_muted:
            await callback_query.answer("🔊 Already unmuted!", show_alert=True)
            return
        is_muted = False
        await callback_query.answer("🔊 Audio unmuted!", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_vol_up":
        audio_config['volume'] = 200
        save_state()
        await callback_query.answer("🔊 Volume: Max (200%)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_vol_down":
        audio_config['volume'] = 100
        save_state()
        await callback_query.answer("🔉 Volume: 100%", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_bass_up":
        audio_config['bass'] = 60
        audio_config['highpass'] = True
        save_state()
        await callback_query.answer("🎸 Bass: Max (60/∞)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_bass_down":
        audio_config['bass'] = 0
        audio_config['highpass'] = False
        save_state()
        await callback_query.answer("🎸 Bass: Off (0/∞)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_treble_up":
        audio_config['treble'] = 60
        save_state()
        await callback_query.answer("🎵 Treble: Max (60/∞)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_treble_down":
        audio_config['treble'] = 0
        save_state()
        await callback_query.answer("🎵 Treble: Off (0/∞)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_gain_up":
        audio_config['gain'] = 60
        save_state()
        await callback_query.answer("📈 Gain: Max (60/∞)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_gain_down":
        audio_config['gain'] = 0
        save_state()
        await callback_query.answer("📈 Gain: Off (0/∞)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_od_up":
        audio_config['overdrive'] = 100
        save_state()
        await callback_query.answer("🔥 Overdrive: MAX (100)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_od_down":
        audio_config['overdrive'] = 0
        save_state()
        await callback_query.answer("🔥 Overdrive: OFF (0)", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_reset":
        audio_config = {
            'volume': 100,
            'bass': 0,
            'mids': 0,
            'treble': 0,
            'gain': 0,
            'highpass': False,
            'lowpass': False,
            'echo_delay': 70,
            'echo_decay': 0.32,
            'freq_shift': 0.0,
            'pre_gain': 1.0,
            'overdrive': 0,
            'overdrive_gain': 1.0,
            'overdrive_tone': 0.5,
            'reverb_room': 0,
            'reverb_damp': 0.5,
            'stereo_width': 0,
        }
        _filter_cache.clear()
        save_state()
        await callback_query.answer("🔄 All effects reset!", show_alert=True)
        await refresh_panel(client, callback_query)
    elif data == "panel_list":
        if not forward_chats:
            list_text = "📭 **No active forwarding**"
        else:
            chat_list = "\n".join(f"• `{c}`" for c in list(forward_chats)[:15])
            if len(forward_chats) > 15:
                chat_list += f"\n• ... and {len(forward_chats)-15} more"
            list_text = f"""
🔗 **Forwarding Chats**

━━━━━━━━━━━━━━━━━━━━
📊 **Total:** {len(forward_chats)}
━━━━━━━━━━━━━━━━━━━━
{chat_list}
"""
        keyboard = build_keyboard([
            ("⬅️ Back", "panel_back", ButtonStyle.PRIMARY)
        ], row_width=1)
        await callback_query.edit_message_text(
            list_text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard
        )
    elif data == "panel_back":
        await refresh_panel(client, callback_query)
    elif data == "panel_close":
        try:
            await callback_query.message.delete()
            await callback_query.answer("✅ Panel closed!", show_alert=True)
        except Exception:
            await callback_query.answer("⚠️ Could not close", show_alert=True)

# ==================== REFRESH PANEL FUNCTION ====================

async def refresh_panel(client, callback_query: CallbackQuery):
    recording_status = "🟢 Active" if is_recording else "🔴 Inactive"
    audio_status = "🔇 Muted" if is_muted else "🔊 Live"
    forward_count = len(forward_chats)
    uptime = get_uptime()
    vol_bar = create_progress_bar(min(audio_config['volume'], 200), 200)
    bass_bar = create_progress_bar(min(audio_config['bass'], 60), 60)
    treble_bar = create_progress_bar(min(audio_config['treble'], 60), 60)
    gain_bar = create_progress_bar(min(audio_config['gain'], 60), 60)
    od_bar = create_progress_bar(min(audio_config.get('overdrive', 0), 100), 100)
    panel_text = f"""
🎛️ **Control Panel** (🔄 Refreshed)

━━━━━━━━━━━━━━━━━━━━
📊 **System Status**
• **Recording:** {recording_status}
• **Audio:** {audio_status}
• **Forwarding:** {forward_count} chats
• **Uptime:** {uptime}
• **Source:** `{RECORD_SOURCE}`

━━━━━━━━━━━━━━━━━━━━
🎵 **Audio Effects**
• **Volume:** `{audio_config['volume']}%` {vol_bar}
• **Bass:** `{audio_config['bass']}/∞` {bass_bar}
• **Treble:** `{audio_config['treble']}/∞` {treble_bar}
• **Gain:** `{audio_config['gain']}/∞` {gain_bar}
• **Overdrive:** `{audio_config.get('overdrive', 0)}/100` {od_bar}
• **Echo:** `{audio_config['echo_delay']}ms @ {audio_config['echo_decay']}`

━━━━━━━━━━━━━━━━━━━━
📖 **Use buttons below to control**
"""
    keyboard = build_keyboard([
        ("🔇 Mute", "panel_mute", ButtonStyle.DANGER),
        ("🔊 Unmute", "panel_unmute", ButtonStyle.SUCCESS),
        ("🔉 Volume -", "panel_vol_down", ButtonStyle.PRIMARY),
        ("🔊 Volume +", "panel_vol_up", ButtonStyle.PRIMARY),
        ("⬅️ Bass -", "panel_bass_down", ButtonStyle.PRIMARY),
        ("➡️ Bass +", "panel_bass_up", ButtonStyle.PRIMARY),
        ("⬅️ Treble -", "panel_treble_down", ButtonStyle.PRIMARY),
        ("➡️ Treble +", "panel_treble_up", ButtonStyle.PRIMARY),
        ("⬅️ Gain -", "panel_gain_down", ButtonStyle.PRIMARY),
        ("➡️ Gain +", "panel_gain_up", ButtonStyle.PRIMARY),
        ("🔥 Overdrive -", "panel_od_down", ButtonStyle.PRIMARY),
        ("🔥 Overdrive +", "panel_od_up", ButtonStyle.PRIMARY),
        ("🔄 Reset", "panel_reset", ButtonStyle.DANGER),
        ("📋 List", "panel_list", ButtonStyle.PRIMARY),
        ("❌ Close", "panel_close", ButtonStyle.DANGER),
    ], row_width=2)
    try:
        await callback_query.edit_message_text(
            panel_text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard
        )
    except Exception as e:
        logger.debug(f"Refresh_panel edit failed, resending: {e}")
        try:
            await callback_query.message.delete()
            await callback_query.message.reply_text(
                panel_text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=keyboard
            )
        except Exception:
            pass

# ==================== DYNAMIC CLIENT COMMANDS ====================

@bot_app.on_message(pyro_filters.command("set") & authorized_only())
async def cmd_set(client, message):
    parts = message.text.split()
    if len(parts) < 5:
        await message.reply(
            "❌ **Usage:** `/set <api_id> <api_hash> <string_session> <record_groupid>`\n\n"
            "📖 **Example:** `/set 12345 abcdef... BQ... -1001234567890`"
        )
        return
    try:
        api_id = int(parts[1])
        api_hash = parts[2]
        string_session = parts[3]
        record_groupid = int(parts[4])
    except ValueError:
        await message.reply("❌ **Invalid input format!** Make sure api_id and record_groupid are numbers.")
        return
    user_id = message.from_user.id
    success, msg = await start_dynamic_client(user_id, api_id, api_hash, string_session, record_groupid)
    if success:
        await message.reply(
            f"✅ **Dynamic client started for you!**\n\n"
            f"📡 **Record group:** `{record_groupid}`\n"
            f"💡 Use `/djoin <target_id>` to forward audio to other chats."
        )
    else:
        await message.reply(f"❌ **Failed to start dynamic client:** `{msg}`")

@bot_app.on_message(pyro_filters.command("djoin") & authorized_only())
async def cmd_djoin(client, message):
    parts = message.text.split()
    if len(parts) < 2:
        await message.reply("❌ **Usage:** `/djoin <target_group_id>`")
        return
    try:
        target = int(parts[1])
    except ValueError:
        await message.reply("❌ **Invalid target ID.**")
        return
    user_id = message.from_user.id
    success, msg = await dynamic_join(user_id, target)
    if success:
        fwd_count = len(dynamic_clients.get(user_id, {}).get('forward_chats', set()))
        await message.reply(
            f"✅ **Joined target chat!**\n\n"
            f"🎯 **Target:** `{target}`\n"
            f"🔗 **Your active forwards:** {fwd_count}"
        )
    else:
        await message.reply(f"❌ **Failed to join:** `{msg}`")

@bot_app.on_message(pyro_filters.command("dstop") & authorized_only())
async def cmd_dstop(client, message):
    user_id = message.from_user.id
    success, msg = await stop_dynamic_client(user_id)
    if success:
        await message.reply("✅ **Dynamic client stopped.**")
    else:
        await message.reply(f"❌ **Error:** `{msg}`")

# ==================== MULTI USERBOT COMMANDS ====================

@bot_app.on_message(pyro_filters.command("adduserbot") & pyro_filters.user(OWNER_ID))
async def cmd_adduserbot(client, message):
    """Start login flow for a new extra userbot (max 5)"""
    if len(extra_userbots) >= MAX_EXTRA_USERBOTS:
        await message.reply(f"❌ **Max {MAX_EXTRA_USERBOTS} extra userbots already added!**\nUse `/removeuserbot <slot>` first.")
        return

    # Find free slot 1..5
    free_slot = None
    for i in range(1, MAX_EXTRA_USERBOTS + 1):
        if i not in extra_userbots:
            free_slot = i
            break
    if free_slot is None:
        await message.reply("❌ No free slot.")
        return

    owner_id = message.from_user.id
    pending_logins[owner_id] = {
        "step": "phone",
        "slot": free_slot,
        "phone": None,
        "phone_code_hash": None,
        "client": None,
    }
    await message.reply(
        f"📱 **Add Userbot (slot {free_slot})**\n\n"
        f"Send phone number with country code.\n"
        f"Example: `+919876543210`\n\n"
        f"Send /cancel to abort."
    )

@bot_app.on_message(pyro_filters.command(["adduserbotsession", "addsession"]) & pyro_filters.user(OWNER_ID))
async def cmd_adduserbotsession(client, message):
    """Session string se hi userbot login - koi phone/OTP/2FA nahi"""
    if len(extra_userbots) >= MAX_EXTRA_USERBOTS:
        await message.reply(
            f"❌ **Max {MAX_EXTRA_USERBOTS} extra userbots already added!**\n"
            f"Use `/removeuserbot <slot>` first."
        )
        return

    parts = message.text.split(None, 1)
    session_string = parts[1].strip() if len(parts) > 1 else ""

    if not session_string:
        await message.reply(
            "🔑 **Session se Userbot Add**\n\n"
            "**Usage:** `/adduserbotsession <session_string>`\n\n"
            "Bas apne account ka session string bhejo, account direct login ho jayega.\n"
            "Phone / OTP / 2FA kuch nahi chahiye.\n\n"
            "Example:\n"
            "`/adduserbotsession BQAB...xyz`"
        )
        return

    # Basic sanity check
    if len(session_string) < 50 or " " in session_string:
        await message.reply(
            "❌ **Ye valid session string nahi lag raha.**\n\n"
            "Session string lambi hoti hai (300+ characters), ek hi line me, bina space.\n"
            "Poora string copy karke bhejo."
        )
        return

    # Free slot dhoondo
    free_slot = None
    for i in range(1, MAX_EXTRA_USERBOTS + 1):
        if i not in extra_userbots:
            free_slot = i
            break
    if free_slot is None:
        await message.reply("❌ No free slot. Pehle `/removeuserbot <slot>` karo.")
        return

    status_msg = await message.reply(f"⏳ Session se login ho raha hai... (slot {free_slot})")

    ok, msg = await start_extra_userbot(free_slot, session_string)
    if not ok:
        await status_msg.edit_text(
            f"❌ **Login fail (slot {free_slot}):**\n`{msg}`\n\n"
            "Check karo: session string poora hai, expire nahi hua, aur sahi account ka hai."
        )
        return

    ub = extra_userbots.get(free_slot, {})
    await status_msg.edit_text(
        f"✅ **Userbot added in slot {free_slot}!**\n\n"
        f"👤 Name: `{msg}`\n"
        f"📱 Phone: `{ub.get('phone') or '-'}`\n"
        f"🆔 ID: `{ub.get('user_id', '-')}`\n"
        f"🎯 Auto-selected. Use `/select` to manage.\n"
        f"📋 `/listuserbots` to see all."
    )

    # Security: session string wala message delete kar do (agar possible ho)
    try:
        await message.delete()
        await client.send_message(
            message.chat.id,
            "🔒 Session string wala message delete kar diya gaya."
        )
    except Exception:
        pass

@bot_app.on_message(pyro_filters.command("cancel") & pyro_filters.user(OWNER_ID))
async def cmd_cancel_login(client, message):
    owner_id = message.from_user.id
    if owner_id in pending_logins:
        state = pending_logins.pop(owner_id)
        if state.get("client"):
            try:
                await state["client"].disconnect()
            except Exception:
                pass
        await message.reply("❌ Login cancelled.")
    else:
        await message.reply("Nothing to cancel.")

@bot_app.on_message(
    pyro_filters.text
    & pyro_filters.user(OWNER_ID)
    & pyro_filters.create(lambda _, __, m: m.from_user and m.from_user.id in pending_logins)
)
async def handle_userbot_login_steps(client, message):
    """Handle phone / OTP / 2FA password during /adduserbot flow"""
    owner_id = message.from_user.id
    state = pending_logins.get(owner_id)
    if not state:
        return

    text = (message.text or "").strip()
    if text.startswith("/"):
        return  # let other commands work

    step = state["step"]
    slot = state["slot"]

    try:
        if step == "phone":
            phone = text.replace(" ", "")
            if not phone.startswith("+") or len(phone) < 8:
                await message.reply("❌ Invalid phone. Send like `+919876543210`")
                return

            temp_client = Client(
                f"login_tmp_{slot}",
                api_id=API_ID,
                api_hash=API_HASH,
                in_memory=True
            )
            await temp_client.connect()
            sent = await temp_client.send_code(phone)
            state["phone"] = phone
            state["phone_code_hash"] = sent.phone_code_hash
            state["client"] = temp_client
            state["step"] = "otp"
            await message.reply(
                f"✅ Code sent to `{phone}`\n\n"
                f"📩 Now send the **OTP code** you received."
            )

        elif step == "otp":
            code = text.replace(" ", "").replace("-", "")
            temp_client = state["client"]
            try:
                await temp_client.sign_in(
                    phone_number=state["phone"],
                    phone_code_hash=state["phone_code_hash"],
                    phone_code=code
                )
            except Exception as e:
                err = str(e)
                if "SESSION_PASSWORD_NEEDED" in err or "password" in err.lower():
                    state["step"] = "2fa"
                    await message.reply("🔐 **2FA enabled.** Send your cloud password.")
                    return
                else:
                    await message.reply(f"❌ OTP failed: `{err}`\nTry /adduserbot again.")
                    pending_logins.pop(owner_id, None)
                    try:
                        await temp_client.disconnect()
                    except Exception:
                        pass
                    return

            # Login success without 2FA
            session_string = await temp_client.export_session_string()
            await temp_client.disconnect()
            pending_logins.pop(owner_id, None)

            ok, msg = await start_extra_userbot(slot, session_string, phone=state["phone"])
            if ok:
                await message.reply(
                    f"✅ **Userbot added in slot {slot}!**\n\n"
                    f"👤 Name: `{msg}`\n"
                    f"📱 Phone: `{state['phone']}`\n"
                    f"🎯 Auto-selected. Use `/select` to manage.\n"
                    f"📋 `/listuserbots` to see all."
                )
            else:
                await message.reply(f"❌ Started but failed: `{msg}`")

        elif step == "2fa":
            password = text
            temp_client = state["client"]
            try:
                await temp_client.check_password(password)
            except Exception as e:
                await message.reply(f"❌ Wrong password: `{e}`\nTry again or /cancel")
                return

            session_string = await temp_client.export_session_string()
            await temp_client.disconnect()
            pending_logins.pop(owner_id, None)

            ok, msg = await start_extra_userbot(slot, session_string, phone=state["phone"])
            if ok:
                await message.reply(
                    f"✅ **Userbot added in slot {slot}!**\n\n"
                    f"👤 Name: `{msg}`\n"
                    f"📱 Phone: `{state['phone']}`\n"
                    f"🎯 Auto-selected. Use `/select` to manage."
                )
            else:
                await message.reply(f"❌ Failed: `{msg}`")

    except Exception as e:
        logger.error(f"Login flow error: {e}")
        await message.reply(f"❌ Error: `{e}`\nUse /cancel and try again.")
        pending_logins.pop(owner_id, None)

@bot_app.on_message(pyro_filters.command("listuserbots") & authorized_only())
async def cmd_listuserbots(client, message):
    if not extra_userbots:
        await message.reply(
            "📭 **No extra userbots added.**\n\n"
            "Use `/adduserbot` (owner) to add up to 5."
        )
        return

    lines = []
    for slot in range(1, MAX_EXTRA_USERBOTS + 1):
        ub = extra_userbots.get(slot)
        if not ub:
            lines.append(f"`{slot}.` ⚪ Empty")
            continue
        sel = "✅" if slot in selected_slots else "⬜"
        lines.append(
            f"`{slot}.` {sel} **{ub.get('name', 'userbot')}**\n"
            f"    📱 `{ub.get('phone', '-')}` | 🆔 `{ub.get('user_id', '-')}`\n"
            f"    🔗 Forwards: {len(ub.get('forward_chats', set()))}"
        )

    sel_list = ", ".join(str(s) for s in sorted(selected_slots)) or "none"
    await message.reply(
        f"🤖 **Extra Userbots** (max {MAX_EXTRA_USERBOTS})\n\n"
        + "\n\n".join(lines)
        + f"\n\n━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 **Selected:** {sel_list}\n"
        f"💡 `/select all` or `/select 1 2 3`"
    )

@bot_app.on_message(pyro_filters.command("select") & authorized_only())
async def cmd_select(client, message):
    """ /select all  |  /select 1 2 3  |  /select none """
    global selected_slots
    parts = message.text.split()
    if len(parts) < 2:
        sel = ", ".join(str(s) for s in sorted(selected_slots)) or "none"
        await message.reply(
            f"🎯 **Current selection:** {sel}\n\n"
            f"**Usage:**\n"
            f"`/select all` — select all slots\n"
            f"`/select none` — deselect all\n"
            f"`/select 1 2 3` — select specific slots"
        )
        return

    arg = parts[1].lower()
    if arg == "all":
        selected_slots = set(extra_userbots.keys())
        save_userbots_state()
        await message.reply(f"✅ Selected **all** ({len(selected_slots)}) userbots.")
    elif arg in ("none", "off", "clear"):
        selected_slots = set()
        save_userbots_state()
        await message.reply("✅ Selection cleared. Only main userbot will be used for /join.")
    else:
        # parse numbers
        new_sel = set()
        for p in parts[1:]:
            try:
                n = int(p)
                if n in extra_userbots:
                    new_sel.add(n)
                else:
                    await message.reply(f"⚠️ Slot `{n}` is empty / not added.")
            except ValueError:
                await message.reply(f"❌ Invalid: `{p}`")
                return
        selected_slots = new_sel
        save_userbots_state()
        names = ", ".join(f"userbot{s}" for s in sorted(selected_slots)) or "none"
        await message.reply(f"✅ Selected: **{names}**")

@bot_app.on_message(pyro_filters.command("removeuserbot") & pyro_filters.user(OWNER_ID))
async def cmd_removeuserbot(client, message):
    parts = message.text.split()
    if len(parts) < 2:
        await message.reply("❌ **Usage:** `/removeuserbot <slot>`\nExample: `/removeuserbot 1`")
        return
    try:
        slot = int(parts[1])
    except ValueError:
        await message.reply("❌ Slot must be a number (1-5)")
        return
    if slot not in extra_userbots:
        await message.reply(f"⚠️ Slot `{slot}` is empty.")
        return
    ok, msg = await stop_extra_userbot(slot)
    if ok:
        await message.reply(f"✅ **userbot{slot} removed and stopped.**")
    else:
        await message.reply(f"❌ Error: `{msg}`")

# ==================== SET RECORD GROUP COMMAND ====================

@bot_app.on_message(pyro_filters.command("setrecordgroup") & pyro_filters.user(OWNER_ID))
async def cmd_setrecordgroup(client, message):
    global RECORD_SOURCE, is_recording
    parts = message.text.split()
    if len(parts) < 2:
        await message.reply(
            f"❌ **Usage:** `/setrecordgroup <chat_id>`\n\n"
            f"📖 **Example:** `/setrecordgroup -1003970175858`\n\n"
            f"📊 **Current source:** `{RECORD_SOURCE}`"
        )
        return
    chat_id_str = re.sub(r'[^\d-]', '', parts[1])
    try:
        new_source = int(chat_id_str)
        old_source = RECORD_SOURCE
        if new_source == old_source:
            await message.reply(f"ℹ️ **This is already the current source chat!**\n\n📡 **Current source:** `{new_source}`")
            return
        status_msg = await message.reply(f"🔄 **Changing source from `{old_source}` to `{new_source}`...**")
        if is_recording:
            try:
                await call_py.leave_call(old_source)
                is_recording = False
                logger.info(f"Left old source: {old_source}")
            except Exception as e:
                logger.warning(f"Could not leave old source: {e}")
        RECORD_SOURCE = new_source
        save_state()
        if is_recording:
            success, error = await join_call_safe(new_source)
            if success:
                await call_py.record(new_source, RecordStream(True, AUDIO_PARAMETERS))
                is_recording = True
                await status_msg.edit_text(
                    f"✅ **Source chat changed successfully!**\n\n"
                    f"📡 **Old:** `{old_source}`\n"
                    f"🎯 **New:** `{new_source}`\n"
                    f"📊 **Status:** 🟢 Recording"
                )
            else:
                is_recording = False
                await status_msg.edit_text(
                    f"⚠️ **Source changed but failed to join!**\n\n"
                    f"📡 **New source:** `{new_source}`\n"
                    f"⚠️ **Error:** `{error}`\n"
                    f"💡 Use `/record` to try again"
                )
        else:
            await status_msg.edit_text(
                f"✅ **Source chat changed successfully!**\n\n"
                f"📡 **Old:** `{old_source}`\n"
                f"🎯 **New:** `{new_source}`\n"
                f"📊 **Status:** 🔴 Standby\n\n"
                f"💡 Use `/record` to start"
            )
        logger.info(f"Source changed from {old_source} to {new_source} by owner")
    except ValueError:
        await message.reply(f"❌ **Invalid chat ID!**\n\n📖 **You entered:** `{parts[1]}`")
    except Exception as e:
        await message.reply(f"❌ **Error:** `{str(e)}`")

# ==================== STEALTH / MIC-BLINK COMMANDS ====================

@bot_app.on_message(pyro_filters.command(["stealth", "micblink"]) & authorized_only())
async def cmd_stealth(client, message):
    """MicBlink: doosron ko muted dikho, audio phir bhi jaaye."""
    ensure_watchdog()
    parts = message.text.split()
    if len(parts) >= 2:
        action = parts[1].lower()

        if action in ("on", "1", "yes", "true"):
            STEALTH['enabled'] = True
            targets = [t for t in _iter_targets() if t[1] != RECORD_SOURCE]
            ok = 0
            for call_obj, chat_id, chats_set, label in targets:
                if await _apply_stealth(call_obj, chat_id):
                    ok += 1
                await asyncio.sleep(0.03)
            await message.reply(
                f"🕶️ **Stealth ON** (`{VERSION}`)\n\n"
                f"Ab doosron ko tumhare userbots **muted** dikhenge,\n"
                f"par audio pehle jaisa hi jaata rahega.\n\n"
                f"✅ Applied: `{ok}/{len(targets)}`\n"
                f"⚠️ Error: `{STEALTH['last_error'] or 'none'}`"
            )
            return

        if action in ("off", "0", "no", "false"):
            STEALTH['enabled'] = False
            await message.reply("🕶️ **Stealth OFF** - ab normal mode (mic khula dikhega)")
            return

        if action == "reassert" and len(parts) >= 3:
            try:
                STEALTH['reassert_sec'] = max(5, int(parts[2]))
            except ValueError:
                await message.reply(f"❌ **Invalid value:** `{parts[2]}`")
                return
            await message.reply(f"✅ **Re-assert interval:** `{STEALTH['reassert_sec']}s`")
            return

    targets = [t for t in _iter_targets() if t[1] != RECORD_SOURCE]
    lines = []
    now = time.monotonic()
    for call_obj, chat_id, chats_set, label in targets:
        st = _stat(call_obj, chat_id)
        ts = st.get('stealth_ts', 0.0)
        age = f"{now - ts:.0f}s" if ts else "—"
        mark = "🔇 muted" if st.get('stealth_ok') else "🔊 unmuted"
        lines.append(f"• `{label}` → `{chat_id}` : {mark} (set: {age})")

    status = f"""
🕶️ **Stealth / MicBlink** (`{VERSION}`)

━━━━━━━━━━━━━━━━━━━━
**Mode:** {'🟢 ON (muted dikhta hai)' if STEALTH['enabled'] else '🔴 OFF (normal)'}
**Re-assert:** har `{STEALTH['reassert_sec']}s`
**Applied:** `{STEALTH['ok']}` | **Failed:** `{STEALTH['fail']}`
**Last error:** `{STEALTH['last_error'] or 'none'}`
**Raw MTProto:** {'🟢 available' if RAW_OK else '🔴 unavailable'}
━━━━━━━━━━━━━━━━━━━━
{chr(10).join(lines) if lines else '_koi target nahi_'}
━━━━━━━━━━━━━━━━━━━━
💡 `/stealth on` - muted dikho, audio chalta rahe
💡 `/stealth off` - normal mode
💡 `/stealth reassert <sec>`
"""
    await message.reply(status)


# ==================== ANTI-STALL COMMANDS ====================

@bot_app.on_message(pyro_filters.command("antistall") & authorized_only())
async def cmd_antistall(client, message):
    """Audio kabhi ruke na - auto mic-refresh engine."""
    ensure_watchdog()
    parts = message.text.split()
    if len(parts) >= 2:
        action = parts[1].lower()
        if action == "on":
            ANTISTALL['enabled'] = True
            await message.reply("🛡️ **AntiStall ON** - audio ab auto re-arm hoga")
            return
        if action == "off":
            ANTISTALL['enabled'] = False
            await message.reply("⚠️ **AntiStall OFF** - ab sirf manual `/refresh` kaam karega")
            return
        if action in ("keepalive", "stall", "source", "cooldown", "cycle", "gap") and len(parts) >= 3:
            try:
                value = int(parts[2])
            except ValueError:
                await message.reply(f"❌ **Invalid value:** `{parts[2]}`")
                return
            if action == "cycle":
                ANTISTALL['pulse_ms'] = max(0, value)
                _PULSE['last'] = 0.0
                _PULSE['fail_streak'] = 0
                if value <= 0:
                    await message.reply("⏸️ **Pulse OFF** - ab sirf stall-based refresh chalega")
                else:
                    await message.reply(
                        f"✅ **Mic cycle:** har `{max(0, value)}ms` me source mic off→on"
                    )
            elif action == "gap":
                ANTISTALL['cycle_gap_ms'] = max(0, min(500, value))
                await message.reply(f"✅ **Mic off gap:** `{max(0, min(500, value))}ms`")
            elif action == "keepalive":
                ANTISTALL['keepalive_sec'] = max(0, value)
                await message.reply(f"✅ **Proactive refresh:** `{max(0, value)}s` (0 = off)")
            elif action == "stall":
                ANTISTALL['target_stall_ms'] = max(200, value)
                await message.reply(f"✅ **Target stall detect:** `{max(200, value)}ms`")
            elif action == "source":
                ANTISTALL['source_stall_ms'] = max(300, value)
                await message.reply(f"✅ **Source stall detect:** `{max(300, value)}ms`")
            else:
                ANTISTALL['cooldown_ms'] = max(500, value)
                await message.reply(f"✅ **Refresh cooldown:** `{max(500, value)}ms`")
            return
        if action == "rotate" and len(parts) >= 3:
            ANTISTALL['rotate'] = parts[2].lower() in ("on", "1", "yes", "true")
            await message.reply(
                f"✅ **Target rotation:** {'🟢 ON' if ANTISTALL['rotate'] else '🔴 OFF'}"
            )
            return

    now = time.monotonic()
    lines = []
    for call_obj, chat_id, chats_set, label in _iter_targets():
        st = _stat(call_obj, chat_id)
        lines.append(
            f"• `{label}` → `{chat_id}`\n"
            f"   last frame: `{now - st['last_send']:.2f}s` | refresh: `{st['refreshes']}` | fail: `{st['fails']}`"
        )
    src_age = (now - SOURCE_HEALTH['last_frame']) if SOURCE_HEALTH['last_frame'] else -1
    watchdog_on = bool(_watchdog_task and not _watchdog_task.done())
    pulse_ms = ANTISTALL['pulse_ms']
    pulse_line = (f"har `{pulse_ms}ms` (gap `{ANTISTALL['cycle_gap_ms']}ms`)"
                  if pulse_ms > 0 else "🔴 OFF (sirf stall-based)")
    status = f"""
🛡️ **AntiStall Status** (`{VERSION}`)

━━━━━━━━━━━━━━━━━━━━
**Engine:** {'🟢 ON' if ANTISTALL['enabled'] else '🔴 OFF'}
**Watchdog:** {'🟢 running' if watchdog_on else '🔴 stopped'}
**Mic cycle (pulse):** {pulse_line}
**Cycles chal chuke:** `{_PULSE['cycles']}`
**Pulse API:** off=`{_PULSE['off_api']}` | on=`{_PULSE['on_api']}`
**Target rotation:** {'🟢 ON' if ANTISTALL['rotate'] else '🔴 OFF'}
**Target stall:** `{ANTISTALL['target_stall_ms']}ms`
**Source stall:** `{ANTISTALL['source_stall_ms']}ms`
**Cooldown:** `{ANTISTALL['cooldown_ms']}ms`
**Source mic:** {'—' if src_age < 0 else f'{src_age:.2f}s ago'}
**Targets:** `{len(lines)}`
━━━━━━━━━━━━━━━━━━━━
{chr(10).join(lines) if lines else '_koi target nahi_'}
━━━━━━━━━━━━━━━━━━━━
💡 `/antistall on|off`
💡 `/antistall cycle <ms>` - mic off/on ki speed (0 = off)
💡 `/antistall gap <ms>` - mic off kitni der rahe
💡 `/antistall rotate on|off` - har cycle me ek target re-arm
💡 `/antistall stall <ms>` | `/antistall source <ms>` | `/antistall cooldown <ms>`
💡 `/refresh` - abhi sab streams re-arm karo
"""
    await message.reply(status)


@bot_app.on_message(pyro_filters.command("refresh") & authorized_only())
async def cmd_refresh(client, message):
    """Manual: saare streams ek-ek karke re-arm (mic off/on) karo."""
    ensure_watchdog()
    status_msg = await message.reply("♻️ **Streams re-arm ho rahe hain...**")
    targets = _iter_targets()
    if not targets:
        await status_msg.edit_text("⚠️ **Koi active forward nahi hai**")
        return
    ok_count = 0
    fail_count = 0
    for call_obj, chat_id, chats_set, label in targets:
        st = _stat(call_obj, chat_id)
        st['last_refresh'] = time.monotonic()
        st['refreshes'] += 1
        if await _refresh_stream(call_obj, chat_id):
            ok_count += 1
        else:
            fail_count += 1
        await asyncio.sleep(0.06)   # stagger - sab ek saath nahi
    if is_recording:
        await refresh_source_stream()
    await status_msg.edit_text(
        f"♻️ **Refresh complete**\n\n"
        f"✅ OK: `{ok_count}`\n"
        f"❌ Fail: `{fail_count}`\n"
        f"📡 Source: `{RECORD_SOURCE}`\n"
        f"🎵 Audio: {'🔇 muted' if is_muted else '🔊 live'}"
    )


# ==================== RESTART COMMAND ====================

@bot_app.on_message(pyro_filters.command("joinlink") & authorized_only())
async def cmd_joinlink(client, message):
    parts = message.text.split()
    if len(parts) < 2:
        await message.reply("❌ **Usage:** `/joinlink <invite_link>`")
        return
    link = parts[1].strip()
    try:
        chat = await user_app.join_chat(link)
        await message.reply(f"✅ **Joined!** Chat: `{chat.id}`")
    except Exception as e:
        error_str = str(e)
        if "USER_ALREADY_PARTICIPANT" in error_str:
            await message.reply("ℹ️ **Already a participant in this chat!**")
        elif "INVITE_REQUEST_SENT" in error_str:
            await message.reply("📩 **Join request sent (pending approval)!**")
        else:
            await message.reply(f"❌ **Error:** `{error_str}`")

@bot_app.on_message(pyro_filters.command("restart") & authorized_only())
async def cmd_restart(client, message):
    global is_recording, is_muted, call_py, forward_chats
    try:
        status_msg = await message.reply(
            "🔄 **Restarting bot...**\n\n"
            "📡 Clearing up all connections..."
        )
        save_state()
        logger.info("🔄 State saved")
        left_count = 0
        failed_count = 0
        try:
            await call_py.leave_call(RECORD_SOURCE)
            left_count += 1
            logger.info(f"Left source: {RECORD_SOURCE}")
        except Exception as e:
            failed_count += 1
            logger.debug(f"Could not leave source: {e}")
        for chat_id in list(forward_chats):
            try:
                await call_py.leave_call(chat_id)
                left_count += 1
                logger.info(f"Left forward chat: {chat_id}")
            except Exception as e:
                failed_count += 1
                logger.debug(f"Could not leave {chat_id}: {e}")
        forward_chats = set()
        is_recording = False
        is_muted = False
        logger.info("🧹 Runtime state cleared")
        stop_success = False
        try:
            await call_py.stop()
            stop_success = True
            logger.info("🛑 PyTgCalls stopped")
        except Exception as e:
            logger.debug(f"PyTgCalls stop error: {e}")
        await asyncio.sleep(2)
        restart_success = False
        try:
            call_py = PyTgCalls(user_app)
            # purana duplicate handler hata diya - wahi ek handler dobara register
            call_py.on_update(
                pytg_filters.stream_frame(Direction.INCOMING, Device.MICROPHONE)
            )(audio_forwarder)
            STREAM_STATS.clear()
            SOURCE_HEALTH['last_frame'] = time.monotonic()
            ensure_watchdog()
            await call_py.start()
            restart_success = True
            logger.info("🔄 PyTgCalls restarted")
        except Exception as e:
            logger.error(f"After restart PyTgCalls failed: {e}")
            restart_success = False
        if restart_success:
            await status_msg.edit_text(
                f"✅ **Bot restarted successfully!**\n\n"
                f"📊 **Cleared:** {left_count} chats\n"
                f"⚠️ **Failed:** {failed_count} chats\n"
                f"📡 **Source:** `{RECORD_SOURCE}`\n"
                f"🔗 **Active Forwards:** {len(forward_chats)}\n"
                f"🔊 **Audio:** {'🔇 Muted' if is_muted else '🔊 Live'}\n"
                f"📊 **Status:** 🟢 Ready\n\n"
                f"💡 **Use `/record` to start again**"
            )
        else:
            await status_msg.edit_text(
                f"⚠️ **Partial restart - check logs!**\n\n"
                f"📊 **Cleared:** {left_count} chats\n"
                f"⚠️ **Failed:** {failed_count} chats\n"
                f"🛑 **PyTgCalls:** {'✅ Stopped' if stop_success else '❌ Failed'}\n"
                f"🔄 **Restart:** {'✅ Success' if restart_success else '❌ Failed'}\n\n"
                f"💡 Manually check the bot status"
            )
        logger.info("✅ Restart completed")
    except Exception as e:
        logger.error(f"Restart error: {e}")
        try:
            await message.reply(
                f"❌ **Restart failed!**\n\n"
                f"⚠️ **Error:** `{str(e)}`\n\n"
                f"💡 Manually restart the bot"
            )
        except Exception:
            logger.error("Could not send error message")

# ==================== MAIN ====================

async def restore_extra_userbots():
    """Load saved sessions and start extra userbots on boot"""
    saved = load_userbots_state()
    if not saved:
        return
    print(f"🔄 Restoring {len(saved)} extra userbot(s)...")
    for slot_str, info in saved.items():
        try:
            slot = int(slot_str)
            session = info.get("session_string", "")
            if not session:
                continue
            ok, msg = await start_extra_userbot(
                slot,
                session,
                name=info.get("name"),
                phone=info.get("phone", "")
            )
            if ok:
                print(f"  ✅ Slot {slot}: {msg}")
            else:
                print(f"  ❌ Slot {slot}: {msg}")
        except Exception as e:
            print(f"  ❌ Slot {slot_str} restore error: {e}")

if __name__ == "__main__":
    load_state()
    print(f"🎵 Audio Forwarder {VERSION} - AntiStall + Multi Userbot")
    print("✅ EQ fixed (RBJ biquad) - bass / mids / treble sach me kaam karte hain")
    print("✅ Vectorized DSP - koi per-sample Python loop nahi")
    print("✅ AntiStall watchdog - /antistall, /refresh")
    print("✅ Stealth / MicBlink - /stealth on  (muted dikho, audio chale)")
    print("✅ Multi-userbot: up to 5 extra slots")
    print("✅ /adduserbotsession  /adduserbot  /select  /listuserbots  /removeuserbot\n")
    if SCIPY_AVAILABLE:
        print("✅ Scipy available - powerful audio processing")
    else:
        print("⚠️ Scipy not available - basic processing only")
        print("   Install with: pip install scipy\n")
    try:
        bot_app.start()
        call_py.start()

        # Restore saved extra userbots
        try:
            loop = asyncio.get_event_loop()
            loop.run_until_complete(restore_extra_userbots())
        except Exception as e:
            print(f"⚠️ Userbot restore warning: {e}")

        print("✅ Online! Use /record then /join")
        print("🛡️ AntiStall /record ya /join par auto-start hota hai")
        print("💡 Session login: /adduserbotsession <session_string>")
        print("💡 Multi-userbot: /adduserbot → OTP → /select all → /join <id>")
        print("💡 Unlimited: /level, /bass, /mids, /treble, /gain, /overdrive")
        idle()
    except KeyboardInterrupt:
        print("\n🛑 Shutting down...")
    except Exception as e:
        print(f"❌ Fatal error: {e}")
    finally:
        # Cleanup main
        try:
            for chat in list(forward_chats):
                try:
                    call_py.leave_call(chat)
                except Exception:
                    pass
            try:
                call_py.leave_call(RECORD_SOURCE)
            except Exception:
                pass
            try:
                call_py.stop()
            except Exception:
                pass
            try:
                bot_app.stop()
            except Exception:
                pass
        except Exception:
            pass
        # Cleanup extra userbots
        for slot in list(extra_userbots.keys()):
            try:
                asyncio.get_event_loop().run_until_complete(stop_extra_userbot(slot))
            except Exception:
                pass
        # Cleanup dynamic clients
        for uid in list(dynamic_clients.keys()):
            try:
                asyncio.get_event_loop().run_until_complete(stop_dynamic_client(uid))
            except Exception:
                pass
        print("✅ Cleanup completed")
