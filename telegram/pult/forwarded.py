import runpy

is_forwarded = runpy.run_path(str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'common/telegram_policy.py'))['is_forwarded']
