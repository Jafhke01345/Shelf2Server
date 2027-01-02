"""Use the graphics chip for video encoding when there is one, and the processor when there is not.

HandBrakeCLI only lists the hardware encoders it can actually use on this machine, so its --help is the detection.
A hardware encode that still fails is redone in software by the caller, so a wrong guess costs minutes, not a movie."""
import re

# Best first. (setting value, name shown to people)
FAMILIES = (("nvenc", "NVIDIA NVENC"), ("qsv", "Intel Quick Sync"), ("vce", "AMD VCE"), ("vt", "Apple VideoToolbox"))
NAMES = dict(FAMILIES)
SETTINGS = ("auto", "software") + tuple(NAMES)
# Presets that already name their encoder, or ask for a codec or quality level the graphics chip should not replace.
KEEP_RE = re.compile(r"nvenc|qsv|vce|videotoolbox|av1|vp8|vp9|prores|ffv1|mpeg-?[24]|theora|production", re.I)

# FFmpeg (upscaling): hardware H.264 encoders, best first, with settings for about the quality of x264 CRF 18.
FFMPEG = (("h264_nvenc", "NVIDIA NVENC", ["-c:v", "h264_nvenc", "-rc", "vbr", "-cq", "19", "-b:v", "0"]),
          ("h264_qsv", "Intel Quick Sync", ["-c:v", "h264_qsv", "-global_quality", "20", "-pix_fmt", "nv12"]),
          ("h264_amf", "AMD AMF", ["-c:v", "h264_amf", "-rc", "cqp", "-qp_i", "19", "-qp_p", "21"]),
          ("h264_videotoolbox", "Apple VideoToolbox", ["-c:v", "h264_videotoolbox", "-q:v", "65"]))


def parse_handbrake(help_text):
    return re.findall(r"^\s+((?:nvenc|qsv|vce|vt)_h26[45])\s*$", help_text or "", re.M)


def families(found):
    return [key for key, _ in FAMILIES if any(e.startswith(key + "_") for e in found)]


def choose(setting, found, preset):
    """The HandBrake encoder to use instead of the preset's software one, or "" to leave the preset alone."""
    setting = setting if setting in SETTINGS else "auto"
    if setting == "software" or KEEP_RE.search(preset or ""):
        return ""
    codec = "h265" if re.search(r"h\.?265|hevc", preset or "", re.I) else "h264"
    for key in ([k for k, _ in FAMILIES] if setting == "auto" else [setting]):
        if key + "_" + codec in found:
            return key + "_" + codec
    return ""


def handbrake_args(encoder):
    # The preset's profile and level were meant for x264/x265. VideoToolbox quality runs 0-100, higher is better.
    args = ["-e", encoder, "--encoder-profile", "auto", "--encoder-level", "auto"]
    return args + (["-q", "60"] if encoder.startswith("vt_") else [])


def ffmpeg_available(listing):
    """Hardware encoders this FFmpeg was built with. Built in does not mean usable, so the caller still tries them.
    If the list cannot be read, NVENC is tried, as before."""
    found = [e for e in FFMPEG if re.search(r"\b%s\b" % e[0], listing or "")]
    return found or [FFMPEG[0]]
