"""Cheap capability checks: existence is not model inference validation."""
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile


def startup_checks(root, *, module_available=None, config_path=None):
    from .platform import find_ffmpeg
    from .model_registry import bundled_detector_path
    from .ui_assets import REQUIRED_FILES
    from .win11_launcher import resolve_detector_model_path
    def installed(name):
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError, AttributeError):
            return False
    available = module_available or installed
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    root = Path(root)
    checks = {}
    def check(key, ok, message):
        checks[key] = {'ok': bool(ok), 'message': message}
    check('ffmpeg', find_ffmpeg() is not None, '录像与片段导出需要 ffmpeg')
    check('onnxruntime', available('onnxruntime'), '对象检测需要 onnxruntime')
    models = []
    if config_path:
        try:
            import json
            venue = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
            models = [c['detector']['model'] for c in venue.get('cameras', [])
                      if c.get('enabled', True) and c.get('detector', {}).get('engine') != 'none'
                      and c.get('detector', {}).get('model')]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    if not models:
        models = [bundled_detector_path(base),
                  bundled_detector_path(Path(sys.executable).parent)]
        model_ok = any(Path(p).is_file() for p in models)
    else:
        paths = map(resolve_detector_model_path, models)
        model_ok = all(p and Path(p).is_file() for p in paths)
    check('detector_model', model_ok, '检测模型文件存在性（不代表推理验证通过）')
    try:
        from .vus_runtime import bundled_root, verify_bundled
        vendor = bundled_root()
        if vendor is None:
            raise FileNotFoundError('VUS 清单缺失')
        verify_bundled(vendor)
        vus_ok = True
    except Exception:
        vus_ok = False
    check('vus_manifest', vus_ok, '变化观察运行时及清单校验')
    check('ui_resources', all((base/'scam/ui'/p).is_file() for p in REQUIRED_FILES),
          '工作台资源完整性')
    try:
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=root) as handle:
            handle.write(b'check')
            handle.flush()
        writable = True
    except OSError:
        writable = False
    check('data_writable', writable, '数据目录可写' if writable else '数据目录不可写')
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        free = 0
    check('disk_space', free >= 1024**3, '可用空间需至少 1 GiB')
    checks['disk_space']['free_bytes'] = free
    torch = available('torch')
    check('local_l2_l3', torch, '本地 L2/L3 依赖已包含（模型需另行配置）' if torch
          else '本地 L2/L3 不可用（未包含 torch）')
    return checks
