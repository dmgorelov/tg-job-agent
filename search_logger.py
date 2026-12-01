"""Индивидуальное бизнес-логирование операций поиска для каждого пользователя (logs/search_operations_<USR-XXXXXX>.log)."""
import logging, os, re
from logging.handlers import RotatingFileHandler

LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)
_loggers: dict[str, logging.Logger] = {}

def _clean(val: str) -> str:
    if not val:
        return "не указаны"
    return re.sub(r"\s{2,}", " ", re.sub(r"[\r\n\t]+", " ", str(val)).replace("|", "/")).strip()

def log_search_operation(public_uid: str, operation: str, keywords: str, details: str) -> None:
    safe_uid = re.sub(r"[^A-Za-z0-9_-]", "", public_uid or "SYSTEM") or "SYSTEM"
    if safe_uid not in _loggers:
        lg = logging.getLogger(f"search_ops_{safe_uid}")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        fh = RotatingFileHandler(os.path.join(LOG_DIR, f"search_operations_{safe_uid}.log"), maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d | %H:%M:%S"))
        lg.addHandler(fh)
        _loggers[safe_uid] = lg
    _loggers[safe_uid].info(f"{_clean(operation)} | Ключевые слова: {_clean(keywords)} | Параметры: {_clean(details)}")
