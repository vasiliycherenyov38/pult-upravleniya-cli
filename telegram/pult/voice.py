"""Use the common voice implementation while keeping the role's socket."""
import runpy

_shared = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/voice.py'))
process = _shared['process']
transcribe = _shared['transcribe']
