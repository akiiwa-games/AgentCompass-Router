"""Environment variables as the user has set them, including Windows user variables set after this process started."""
import os
from pathlib import Path


def user_env(name):
    """Also see Windows user variables set after the parent process started."""
    value = os.environ.get(name)
    if not value and os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                value = winreg.QueryValueEx(key, name)[0]
        except OSError:
            pass
    return value if isinstance(value, str) and value else None


CONSULT_HOME_ENV = 'PRO_CONSULT_HOME'


def consult_home_setting():
    """The ChatGPT Web bridge home the user configured, or None. The one place that says where it is: the consultation
    client (skills/chatgpt-pro-consult, which writes the submissions record there) and the router (which reads it) both
    resolve it here, so they cannot read different folders."""
    value = user_env(CONSULT_HOME_ENV)
    return Path(os.path.expandvars(value)).expanduser() if value else None
