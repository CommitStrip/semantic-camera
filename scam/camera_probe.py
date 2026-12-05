"""Bound the HTTP connection test and concurrent native camera operations."""
import threading
import time

_slot = threading.BoundedSemaphore(1)


def probe_camera(source_kind, source, *, timeout_s=5.0, capture=None):
    from . import ui_api
    from .ui_api import mask_source
    timeout_s = min(5.0, max(0.0, float(timeout_s)))
    started = time.monotonic()
    failure = {'ok': False, 'reasons': ['timeout'], 'width': None, 'height': None,
               'screenshot': None, 'masked': mask_source(source), 'elapsed_ms': 0}
    if not _slot.acquire(blocking=False):
        return failure
    done = threading.Event()
    result = []
    if capture is None:
        def capture(target):
            import base64
            import cv2
            if isinstance(target, str) and target.lower().startswith(('rtsp://', 'http://', 'https://')):
                cap = cv2.VideoCapture(target, cv2.CAP_FFMPEG,
                    [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                     cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000])
            else:
                cap = cv2.VideoCapture(target)
            try:
                ok, frame = cap.read()
                if not ok or frame is None:
                    return {'ok': False, 'reason': 'no_frame'}
                height, width = frame.shape[:2]
                encoded, buffer = cv2.imencode('.jpg', frame,
                                              [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                return {'ok': True, 'width': int(width), 'height': int(height),
                        'screenshot': base64.b64encode(buffer.tobytes()).decode('ascii') if encoded else None}
            finally:
                cap.release()
    def run():
        try:
            result.append(ui_api.probe_camera(source_kind, source,
                                              timeout_s=timeout_s, capture=capture))
        except Exception:
            pass
        finally:
            _slot.release()
            done.set()
    threading.Thread(target=run, name='camera-connection-test', daemon=True).start()
    if done.wait(timeout_s) and result:
        return result[0]
    failure['elapsed_ms'] = round((time.monotonic()-started)*1000)
    return failure
