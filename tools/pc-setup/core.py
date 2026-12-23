"""ADB boundary and journalled, reversible package changes. No uninstall or data clearing."""
import hashlib
import ipaddress
import json
import re
import shlex
import subprocess
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime

from home_watchdog import HomeWatchdog
from catalog import candidates, protected, matching_profiles, FEATURES
from home_setup import verify_home, configure_compat, restore_compat, HomeChange, CompatibilityRestoreError, home_roles, bridge

PACKAGE = re.compile(r'(?:android|[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)\Z')
COMPONENT = re.compile(r'[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+\Z')
PEACH = 'com.gathin.tvhome.backdrops/com.gathin.tvhome.MainActivity'
AIRPLAY = 'com.gathin.peachos.airplay'


@dataclass(frozen=True)
class ApkInfo:
    file: Path
    sha256: str
    abis: frozenset[str]


def inspect_apk(file):
    """Validate a file once at the APK boundary, including its native ABIs."""
    if not file.is_file() or file.suffix.lower() != '.apk' or not zipfile.is_zipfile(file):
        raise ValueError('Некорректный APK: ' + str(file))
    with zipfile.ZipFile(file) as archive:
        names = archive.namelist()
        if 'AndroidManifest.xml' not in names:
            raise ValueError('В APK отсутствует AndroidManifest.xml: ' + file.name)
        abis = frozenset(name.split('/')[1] for name in names
                         if name.startswith('lib/') and name.count('/') == 2 and name.endswith('.so'))
    with file.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return ApkInfo(file, digest, abis)


def airplay_compatibility(module, props):
    """An empty result means this companion APK supports the Android OS ABI."""
    sdk = props.get('ro.build.version.sdk', '')
    if not sdk.isdecimal():
        return 'Не удалось определить версию Android для модуля AirPlay.'
    if int(sdk) < 24:
        return 'Для модуля AirPlay нужен Android 7.0 или новее.'
    if not module.abis:
        return 'В APK модуля AirPlay отсутствуют нативные библиотеки.'
    device_abis = set(filter(None, props.get('ro.product.cpu.abilist',
                                            props.get('ro.product.cpu.abi', '')).split(',')))
    if not device_abis.intersection(module.abis):
        return ('Модуль AirPlay поддерживает ' + ', '.join(sorted(module.abis))
                + '; Android устройства: ' + (', '.join(sorted(device_abis)) or 'архитектура не определена') + '.')
    return ''


def packages(output):
    result = set()
    for line in output.splitlines():
        if line.startswith('package:'):
            package = line[8:].strip()
            if not PACKAGE.fullmatch(package):
                raise ValueError('ADB вернул некорректное имя пакета')
            result.add(package)
    return result


def component(output):
    name = next((s.strip() for s in reversed(output.splitlines()) if COMPONENT.fullmatch(s.strip())), '')
    if not name:
        return ''
    package, activity = name.split('/')
    return package + '/' + (package + activity if activity.startswith('.') else activity)


@dataclass
class Device:
    serial: str
    identity: str
    user: int
    props: dict[str, str]
    installed: set[str]
    disabled: set[str]
    user_apps: set[str]
    home: str
    protected_packages: set[str] = field(default_factory=set)
    vendor_home: str = field(init=False)
    locked_home_packages: set[str] = field(init=False)

    def __post_init__(self):
        coocaa_homes = {'com.tianci.movieplatform', 'com.ccos.tv.homepage'}
        firmware_home = self.props.get('persist.service.homepage.pkg', '')
        firmware_class = self.props.get('persist.service.homepage.cls', '')
        skyworth = ('com.smartdevice.global.service' in self.installed
                    or bool(coocaa_homes & self.installed)
                    or any(name in self.props.get(key, '').casefold()
                           for key in ('ro.product.manufacturer', 'ro.product.brand')
                           for name in ('skyworth', 'coocaa')))
        self.vendor_home = ''
        self.locked_home_packages = set()
        if skyworth:
            firmware_home_component = f'{firmware_home}/{firmware_class}'
            if (firmware_home in self.installed and firmware_home not in self.user_apps
                    and firmware_home != PEACH.split('/')[0] and COMPONENT.fullmatch(firmware_home_component)):
                self.vendor_home = component(firmware_home_component)
            self.locked_home_packages = self.installed & (coocaa_homes | {
                'com.google.android.apps.tv.launcherx', 'com.google.android.tvlauncher',
                self.vendor_home.split('/')[0], self.home.split('/')[0],
            })

    @property
    def can_switch_home(self):
        return concrete_home(self.home)

    def supports_home_setup(self, compatible):
        return self.can_switch_home or bool(compatible and self.vendor_home)


def concrete_home(home):
    return bool(home and not home.startswith('android/') and not home.endswith('FallbackHome'))


class Adb:
    LOG_LIMIT = 4 * 1024 * 1024
    LOG_BACKUPS = 2

    def __init__(self, executable, serial='', log=None):
        self.executable, self.serial, self.log = str(executable), serial, log

    def _append_log(self, record):
        if not self.log:
            return
        self.log.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + '\n'
        try:
            # Rotate the journal so a long-lived portable install cannot grow it without bound.
            if self.log.exists() and self.log.stat().st_size + len(line.encode('utf-8')) > self.LOG_LIMIT:
                for index in range(self.LOG_BACKUPS - 1, 0, -1):
                    older = self.log.with_name(f'{self.log.name}.{index}')
                    if older.exists():
                        newer = self.log.with_name(f'{self.log.name}.{index + 1}')
                        if newer.exists():
                            newer.unlink()
                        older.replace(newer)
                newest = self.log.with_name(f'{self.log.name}.1')
                if newest.exists():
                    newest.unlink()
                self.log.replace(newest)
            with self.log.open('a', encoding='utf-8') as stream:
                stream.write(line)
        except OSError:
            pass  # the journal is diagnostic only; never fail an ADB operation because of it

    def run(self, *args, target=True, timeout=40, check=True, stdin=None):
        command = [self.executable] + (['-s', self.serial] if target and self.serial else []) + list(args)
        result = subprocess.run(command, input=stdin, capture_output=True, text=True, encoding='utf-8', errors='replace',
                                timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        output = result.stdout.strip()
        if stdin is None:
            self._append_log({'time': datetime.now().isoformat(), 'args': args, 'code': result.returncode,
                              'stdout': output, 'stderr': result.stderr})
        if not check:
            return (output + '\n' + result.stderr.strip()).strip()
        if result.returncode or re.search(r'(^|\n)(Error:|Security exception:|Failure\b)', output):
            raise RuntimeError(output + '\n' + result.stderr.strip())
        return output

    def shell(self, *args):
        # ADB forwards a command to Android's shell. Quote at that boundary so
        # empty bridge fields and service classes containing '$' remain literal.
        return self.run('shell', ' '.join(shlex.quote(str(arg)) for arg in args))


def wifi_endpoint(value):
    match = re.fullmatch(r'(\[[0-9A-Fa-f:]+\]|[0-9.]+):([0-9]{1,5})', value.strip())
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError('Введите IP и порт с экрана телевизора, например 192.168.1.100:37123.')
    try:
        address = ipaddress.ip_address(match[1].strip('[]'))
    except ValueError:
        raise ValueError('Некорректный IP-адрес. Сверьте его с экраном отладки на ТВ.') from None
    return (f'[{address}]' if address.version == 6 else str(address)), int(match[2])


def wifi_services(adb):
    """List ADB mDNS records without connecting to discovered devices."""
    output = adb.run('mdns', 'services', target=False, timeout=10)
    targets = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[1].rstrip('.') not in ('_adb._tcp', '_adb-tls-connect._tcp'):
            continue
        try:
            host, port = wifi_endpoint(fields[2])
        except ValueError:
            continue
        targets.add(f'{host}:{port}')
    return tuple(sorted(targets))


def pair_wifi(adb, pair_address, connect_address, code, cancelled, progress):
    pair_host, pair_port = wifi_endpoint(pair_address)
    host, port = wifi_endpoint(connect_address)
    if pair_host != host or pair_port == port:
        raise ValueError('Укажите два разных порта одного ТВ: из окна кода и с главного экрана отладки по Wi-Fi.')
    if not re.fullmatch(r'[0-9]{6}', code):
        raise ValueError('Код сопряжения состоит из шести цифр.')
    if cancelled.is_set():
        raise InterruptedError('Сопряжение отменено.')
    progress('Сопрягаю устройство. Оставьте на ТВ открытым окно с кодом…')
    result = adb.run('pair', f'{pair_host}:{pair_port}', target=False, timeout=20, check=False, stdin=code + '\n')
    if not re.search(r'\bSuccessfully paired to\b', result, re.I):
        raise RuntimeError('Сопряжение не подтверждено. Откройте на ТВ новый код и проверьте порт из этого окна.')
    return wait_for_device(adb, f'{host}:{port}', cancelled, progress)


def resolve_home(adb, user):
    return component(adb.shell('cmd', 'package', 'resolve-activity', '--brief', '--user', user,
                               '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME'))


def home_candidates(adb, user):
    output = adb.run('shell', 'cmd', 'package', 'query-activities', '--brief', '--user', str(user),
                     '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME',
                     timeout=8, check=False)
    return sorted({normalized for line in output.splitlines() if (normalized := component(line))})


def diagnostic_report(adb, saved, setup_version):
    current = discover(adb, saved.serial)
    if current.identity != saved.identity:
        raise RuntimeError('Устройство по этому адресу изменилось. Подключитесь заново.')
    candidates = home_candidates(adb, current.user)
    remote = 'PeachOS не установлен'
    if PEACH.split('/')[0] in current.installed:
        try:
            status = bridge(adb, current.user)
            remote = f'подключена: {status.bound}, фильтрация: {status.filter_keys_active}'
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            remote = 'состояние недоступно'
    fields = ('ro.product.manufacturer', 'ro.product.model', 'ro.build.version.release',
              'ro.build.version.sdk', 'ro.build.id')
    props = [re.sub(r'[^\w .()+-]', '', current.props.get(key, ''))[:100] or '—' for key in fields]
    return '\n'.join((f'PeachOS TV Setup {setup_version}', f'Устройство: {props[0]} {props[1]}',
                     f'Android: {props[2]} (SDK {props[3]}), сборка {props[4]}',
                     'Выбранный Home: ' + (current.home or 'не определён'),
                     'Кандидаты Home: ' + (', '.join(candidates) or 'не определены'),
                     'Служба пульта: ' + remote))


def check_home_after_reboot(adb, saved, cancelled, progress, timeout=150):
    current = discover(adb, saved.serial)
    if current.identity != saved.identity or PEACH.split('/')[0] not in current.installed:
        raise ValueError('Проверьте подключённое устройство и наличие PeachOS TV.')
    boot = adb.shell('cat', '/proc/sys/kernel/random/boot_id')
    if not re.fullmatch(r'[0-9a-f-]{36}', boot):
        raise RuntimeError('Android не предоставил идентификатор загрузки. Перезагрузите ТВ вручную и проверьте Home пультом.')
    if cancelled.is_set():
        raise InterruptedError('Проверка отменена.')
    adb.run('reboot', timeout=10, check=False)
    progress('Жду перезагрузку ТВ и восстановление ADB…')
    deadline = time.monotonic() + timeout
    while not cancelled.is_set() and time.monotonic() < deadline:
        state = adb.run('get-state', timeout=5, check=False)
        if state != 'device' and ':' in saved.serial:
            adb.run('connect', saved.serial, target=False, timeout=5, check=False)
        elif state == 'device':
            new_boot = adb.run('shell', 'cat', '/proc/sys/kernel/random/boot_id', timeout=5, check=False)
            if (re.fullmatch(r'[0-9a-f-]{36}', new_boot) and new_boot != boot
                    and adb.run('shell', 'getprop', 'sys.boot_completed', timeout=5, check=False) == '1'):
                current = discover(adb, saved.serial)
                if current.identity != saved.identity:
                    raise ValueError('Устройство по этому адресу изменилось. Подключитесь заново.')
                progress('Android загрузился. Проверяю переход на Home…')
                outcome = verify_home(adb, current.user)
                if outcome:
                    return 'PeachOS открывается после перезагрузки. Проверьте также физическую кнопку Home.'
                return ('PeachOS не подтвердил переход на Home после перезагрузки. '
                        'Сейчас Android выбирает: ' + (current.home or 'не определено')
                        + '. Проверьте Home пультом или воспользуйтесь копией во вкладке «Копии».')
        cancelled.wait(2)
    if cancelled.is_set():
        raise InterruptedError('Ожидание отменено. Если ТВ уже начал перезагрузку, он завершит её самостоятельно.')
    return ('Не удалось дождаться подтверждения загрузки по ADB. Проверьте сеть и отладку на ТВ. '
            'Состояние Home после перезагрузки пока неизвестно.')


def wait_for_device(adb, target, cancelled, progress=lambda text: None, timeout=120):
    """Connection/authentication boundary; never issues commands to Android itself."""
    if cancelled.is_set():
        raise InterruptedError('Подключение отменено. Изменения на устройстве не выполнялись.')
    if target and not re.fullmatch(r'[A-Za-z0-9_.:\[\]-]+', target):
        raise ValueError('Укажите IP:порт или USB-серийный номер без пробелов')
    network = target and ('.' in target or ':' in target)
    if network:
        target = target if ':' in target else target + ':5555'
        progress('Соединение с ' + target + '…')
        response = adb.run('connect', target, target=False, timeout=15, check=False)
    else:
        response = 'Подключите устройство по USB или укажите IP.'
    started = time.monotonic()
    deadline = started + timeout
    awaiting_auth = 'failed to authenticate' in response.casefold()
    initial_grace = response.startswith(('connected to ', 'already connected to '))
    while not cancelled.is_set():
        entries = dict(line.split()[:2] for line in adb.run('devices', target=False).splitlines()[1:]
                       if len(line.split()) >= 2 and not line.startswith('*'))
        if not target:
            if len(entries) > 1:
                raise ValueError('Найдено несколько устройств. Укажите IP или USB-серийный номер.')
            if entries:
                target = next(iter(entries))
        state = entries.get(target)
        if state == 'device':
            adb.serial = target
            return target
        if network and not state and not (awaiting_auth or initial_grace and time.monotonic() < started + 4):
            raise RuntimeError('Не удалось соединиться с ' + target + '. Проверьте IP, сеть и отладку.\n' + response)
        if time.monotonic() >= deadline:
            raise TimeoutError('Разрешение ADB не получено за две минуты. Проверьте запрос на экране ТВ и повторите подключение.')
        progress('Подтвердите «Разрешить отладку» на экране телевизора. Ожидаю…' if state == 'unauthorized' or awaiting_auth
                 else 'Ожидаю устройство. Проверьте отладку и запрос разрешения на экране ТВ…')
        cancelled.wait(0.75)
    raise InterruptedError('Подключение отменено. Изменения на устройстве не выполнялись.')


def discover(adb, target):
    if target:
        if not re.fullmatch(r'[A-Za-z0-9_.:\[\]-]+', target):
            raise ValueError('Укажите IP:порт или серийный номер USB без пробелов')
        if '.' in target or ':' in target:
            target = target if ':' in target else target + ':5555'
            adb.run('connect', target, target=False)
    else:
        devices = [line.split()[0] for line in adb.run('devices', target=False).splitlines()
                   if len(line.split()) == 2 and line.split()[1] == 'device']
        if len(devices) != 1:
            raise ValueError('Укажите IP или USB-серийный номер. Подтвердите отладку на ТВ; при нескольких устройствах выберите одно явно.')
        target = devices[0]
    adb.serial = target
    if adb.run('get-state') != 'device':
        raise RuntimeError('Подтвердите разрешение отладки на телевизоре')
    props = dict(re.findall(r'^\[([^\]]+)\]: \[(.*)\]$', adb.shell('getprop'), re.M))
    user_text = adb.shell('am', 'get-current-user').strip()
    if not user_text.isdecimal():
        raise ValueError('Не удалось определить пользователя Android')
    user = int(user_text)
    identity = device_identity(adb, user, props)
    active_services = set()
    for key in ('enabled_input_methods', 'default_input_method', 'enabled_accessibility_services'):
        value = adb.shell('settings', '--user', user, 'get', 'secure', key)
        for entry in value.split(':'):
            name = entry.split(';')[0].strip()
            if COMPONENT.fullmatch(name): active_services.add(name.split('/')[0])
    return Device(target, identity, user, props,
                  packages(adb.shell('pm', 'list', 'packages', '--user', user)),
                  packages(adb.shell('pm', 'list', 'packages', '-d', '--user', user)),
                  packages(adb.shell('pm', 'list', 'packages', '-3', '--user', user)),
                  resolve_home(adb, user),
                  active_services)


def device_identity(adb, user, props):
    android_id = adb.shell('settings', '--user', user, 'get', 'secure', 'android_id').strip()
    if android_id in ('', 'null', '0'):
        raise ValueError('Не удалось прочитать идентификатор устройства; изменения запрещены')
    text = '\n'.join([android_id, str(user), props.get('ro.serialno', ''), props.get('ro.product.model', '')])
    return hashlib.sha256(text.encode()).hexdigest()


def save_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def show_install_progress(adb, user, stage, done=0, total=0, *, start=False):
    package = PEACH.split('/')[0]
    command = ('start', '-W', '--user', str(user), '-n', package + '/com.gathin.tvhome.InstallProgressActivity') if start else (
        'broadcast', '--user', str(user), '-a', 'com.gathin.tvhome.PC_INSTALL_PROGRESS', '-p', package)
    try:
        adb.run('shell', 'am', *command, '--ei', 'stage', str(stage), '--ei', 'done', str(done),
                '--ei', 'total', str(total), timeout=3)
    except (OSError, subprocess.TimeoutExpired, RuntimeError):
        pass  # Progress is optional on older APKs and firmware.


def apply_plan(adb, device, selected, keep, apk, set_home, backup_root, progress=lambda text: None,
               xiaomi_home_fallback=False, extra_apks=(), expert=False, update_only=False, airplay_apk=None,
               allow_home_redirect=False, show_tv_progress=False, confirm_home=None):
    # Re-read at the mutation boundary: an IP can now belong to a different TV.
    current = discover(adb, device.serial)
    if current.identity != device.identity:
        raise ValueError('Устройство изменилось. Подключитесь заново и проверьте план.')
    if update_only:
        if selected or set_home or allow_home_redirect or xiaomi_home_fallback or extra_apks or airplay_apk or not apk:
            raise ValueError('Режим обновления допускает только APK лаунчера без очистки и смены Home.')
        if PEACH.split('/')[0] not in current.installed:
            raise ValueError('PeachOS TV ещё не установлен. Используйте обычную установку.')
    stock_package = 'com.google.android.tvlauncher'
    if xiaomi_home_fallback and (not set_home or 'xiaomi-aesp0' not in matching_profiles(current.props)
                                 or current.home.split('/')[0] != stock_package):
        raise ValueError('Обход Home доступен только для штатного Google Home на Xiaomi MiTV-AESP0 / Android 9.')
    _, available = candidates(current.props, current.installed, current.user_apps, current.home.split('/')[0])
    for package in selected:
        if package not in current.installed:
            raise ValueError('Пакет больше не установлен: ' + package)
        if package in current.locked_home_packages:
            raise ValueError('Штатный лаунчер Skyworth/Coocaa защищён: ' + package)
        if expert:
            continue
        if package not in available or protected(package, current.home.split('/')[0]) or package in current.protected_packages:
            raise ValueError('Пакет не разрешён для этого устройства: ' + package)
        if set(available[package].features).intersection(keep):
            raise ValueError('Пакет нужен сохраняемой функции: ' + package)
    if set_home and not (apk or extra_apks or PEACH.split('/')[0] in current.installed):
        raise ValueError('Сначала установите PeachOS TV')
    if set_home and not current.supports_home_setup(allow_home_redirect):
        raise ValueError('Исходный Home не определён. Назначьте лаунчер вручную в настройках Android.')
    if allow_home_redirect and (not set_home or xiaomi_home_fallback):
        raise ValueError('Совместимый Home требует назначения Home и не сочетается с отключением штатного лаунчера.')
    if airplay_apk and not (apk or PEACH.split('/')[0] in current.installed):
        raise ValueError('Установите PeachOS TV вместе с модулем AirPlay или перед ним.')
    install_apks = list(dict.fromkeys(([apk] if apk else []) + ([airplay_apk] if airplay_apk else []) + list(extra_apks)))
    installs = []
    for file in install_apks:
        info = inspect_apk(file)
        if file == airplay_apk:
            reason = airplay_compatibility(info, current.props)
            if reason:
                raise ValueError(reason + ' Установка и очистка не начинались.')
        installs.append({'file': str(file), 'sha256': info.sha256, 'confirmed': False,
                         'role': 'airplay' if file == airplay_apk else 'launcher' if file == apk else 'custom'})
    folder = backup_root / (datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    folder.mkdir(parents=True)
    journal = {'version': 1, 'identity': current.identity, 'serial': current.serial, 'user': current.user,
               'props': current.props, 'installed': sorted(current.installed), 'disabled': sorted(current.disabled),
               'original_home': current.home, 'home_attempted': False, 'changes': [], 'complete': False,
               'expert': expert, 'installs': installs, 'update_only': update_only,
               'optional_modules': {'airplay': bool(airplay_apk)}}
    path = folder / 'restore.json'
    save_json(path, journal)
    progress('Резервная копия: ' + str(path))
    # Capture every original state BEFORE the first package change.
    states = {}
    for package in selected:
        if package in current.disabled:
            continue
        dump = adb.shell('dumpsys', 'package', package)
        match = re.search(r'User ' + str(current.user) + r':[^\n]*\benabled=(\d+)', dump)
        if not match or int(match[1]) not in (0, 1):
            raise ValueError('Не определено исходное состояние ' + package + '; ничего не отключено. Копия: ' + str(path))
        states[package] = int(match[1])
    for index, entry in enumerate(installs, 1):
        progress(f'Установка APK {index}/{len(installs)}: ' + Path(entry['file']).name)
        entry['attempted'] = True
        save_json(path, journal)
        adb.run('install', '-r', entry['file'], timeout=180)
        entry['confirmed'] = True
        save_json(path, journal)
    if set_home:
        installed = packages(adb.shell('pm', 'list', 'packages', '--user', current.user))
        if PEACH.split('/')[0] not in installed:
            raise ValueError('PeachOS TV не установлен для этого пользователя; назначение Home и очистка остановлены.')
        if confirm_home is not None:
            progress('Пробный запуск PeachOS…')
            launched = adb.run('shell', 'am', 'start', '-W', '--user', str(current.user), '-n', PEACH, timeout=12)
            if not re.search(r'^Status:\s+ok\s*$', launched, re.M):
                raise RuntimeError('ТВ не подтвердил запуск PeachOS. Штатный Home и приложения сохранены.')
    if set_home and allow_home_redirect and current.vendor_home:
        progress('Настройка совместимого Home для Coocaa…')
        configure_compat(adb, current.user, current.vendor_home, journal,
                         lambda: save_json(path, journal), progress, confirm_home=confirm_home,
                         vendor_home=True)
        journal['home_method'] = 'compatible'
        save_json(path, journal)
    elif set_home:
        progress('Назначение PeachOS главным экраном…')
        roles = home_roles(adb, current.user, current.props.get('ro.build.version.sdk', ''))
        journal['home_roles_before'] = roles
        journal['home_target'] = PEACH
        try: journal['home_generation'] = bridge(adb, current.user).install_generation
        except RuntimeError: journal['home_generation'] = None  # older launcher without this optional bridge
        watchdog = HomeWatchdog(adb, current.user, current.home, target=PEACH)
        journal['home_attempted'] = True
        save_json(path, journal)
        def restore_original_home(watchdog):
            adb.run('shell', 'cmd', 'package', 'set-home-activity', '--user', str(current.user), current.home, check=False)
            if resolve_home(adb, current.user) != component(current.home):
                raise RuntimeError('ТВ не подтвердил исходный Home. Таймер восстановления остаётся активным. Копия: ' + str(path))
            watchdog.confirm()

        def check_remote_home(watchdog):
            if confirm_home is not None:
                seconds = min(45, int(watchdog.remaining_seconds()) - 12)
                if seconds < 5 or not confirm_home(seconds):
                    raise RuntimeError('Переход по кнопке Home не подтверждён. Очистка остановлена.')

        try:
            adb.run('shell', 'cmd', 'package', 'set-home-activity', '--user', str(current.user), PEACH, check=False)
            resolved = resolve_home(adb, current.user)
            progress('Проверка Home через системный запуск и команду ADB…')
            home_verified = verify_home(adb, current.user)
            journal['home_target'] = PEACH
            journal['home_verification'] = home_verified.encode()
            if home_verified:
                check_remote_home(watchdog)
            journal['home_roles_target'] = home_roles(adb, current.user, current.props.get('ro.build.version.sdk', ''))
            save_json(path, journal)
        except Exception as failure:
            try:
                active_home = resolve_home(adb, current.user)
                if not concrete_home(active_home) or active_home in (PEACH, component(current.home)):
                    restore_original_home(watchdog)
            except Exception as rollback_failure:
                raise RuntimeError(str(failure) + '\nНе удалось вернуть исходный Home: ' + str(rollback_failure)
                                   + '\nПодключите устройство и используйте сохранённую копию: ' + str(path)) from failure
            raise
        if home_verified:
            watchdog.confirm()
            journal['home_method'] = 'native' if resolved == PEACH else 'existing_redirect'
            save_json(path, journal)
        else:
            restore_original_home(watchdog)
            if allow_home_redirect:
                progress('Настройка совместимого Home без отключения системных пакетов…')
                configure_compat(adb, current.user, current.home, journal,
                                 lambda: save_json(path, journal), progress, confirm_home=confirm_home)
                journal['home_method'] = 'compatible'
                save_json(path, journal)
            elif not xiaomi_home_fallback:
                try:
                    candidates_home = home_candidates(adb, current.user)
                except (OSError, subprocess.TimeoutExpired):
                    candidates_home = []
                raise RuntimeError('Назначение Home не подтверждено автоматической проверкой перехода. '
                                   'Уже установленные APK сохранены. '
                                   'Исходное назначение возвращено; очистка не выполнялась. '
                                   'Разрешите «Совместимый Home через службу пульта» и проверьте новый план '
                                   'либо снимите «Назначить PeachOS главным экраном». '
                                   'Не отключайте SetupWraith и сетевые службы вручную.\n'
                                   'Кандидаты Home: ' + (', '.join(candidates_home) or 'не определены.'))
        if journal.get('home_method') is None and xiaomi_home_fallback:
            dump = adb.shell('dumpsys', 'package', stock_package)
            match = re.search(r'User ' + str(current.user) + r':[^\n]*\benabled=(\d+)', dump)
            if not match or int(match[1]) not in (0, 1):
                raise ValueError('Не определено исходное состояние штатного Home; ничего не отключено.')
            entry = {'package': stock_package, 'original': int(match[1]), 'confirmed': False}
            watchdog = HomeWatchdog(adb, current.user, current.home, (stock_package, entry['original']), target=PEACH)
            journal['changes'].append(entry)
            save_json(path, journal)
            progress('Обход Xiaomi: обратимое отключение штатного Home…')
            # This boundary must roll back even if ADB fails after applying the command.
            try:
                adb.shell('am', 'start', '--user', current.user, '-n', PEACH)
                adb.shell('pm', 'disable-user', '--user', current.user, stock_package)
                resolved = resolve_home(adb, current.user)
                if resolved != PEACH or not verify_home(adb, current.user):
                    raise RuntimeError('После обхода Xiaomi Home не указывает на PeachOS; очистка остановлена.')
                check_remote_home(watchdog)
            except Exception:
                adb.shell('pm', 'default-state' if entry['original'] == 0 else 'enable', '--user', current.user, stock_package)
                restore_original_home(watchdog)
                raise
            watchdog.confirm()
            entry['confirmed'] = True
            journal['home_method'] = 'xiaomi'
            save_json(path, journal)
    show_status = show_tv_progress and not update_only and bool(
        apk or (states or set_home) and PEACH.split('/')[0] in current.installed)
    if show_status and states:
        show_install_progress(adb, current.user, 2, total=len(states), start=True)
    completed = False
    done = 0
    try:
        for index, (package, state) in enumerate(states.items(), 1):
            progress(f'Отключение {index}/{len(states)}: {package}')
            # Intent is durable before shell runs: even a timeout/disconnect can be restored.
            journal['changes'].append({'package': package, 'original': state, 'confirmed': False})
            save_json(path, journal)
            adb.shell('pm', 'disable-user', '--user', current.user, package)
            disabled = packages(adb.shell('pm', 'list', 'packages', '-d', '--user', current.user, package))
            if package not in disabled:
                raise RuntimeError('Отключение не подтверждено: ' + package + '. Восстановление: ' + str(path))
            journal['changes'][-1]['confirmed'] = True
            save_json(path, journal)
            done = index
            if show_status and index < len(states):
                show_install_progress(adb, current.user, 2, index, len(states))
        journal['complete'] = True
        save_json(path, journal)
        completed = True
    finally:
        if show_status and states:
            show_install_progress(adb, current.user, 3 if completed else 4, done, len(states))
    if show_status and not states:
        show_install_progress(adb, current.user, 3, start=True)
    return path


def read_restore(path):
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError('Файл восстановления слишком большой')
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or raw.get('version') != 1:
        raise ValueError('Неизвестный формат резервной копии')
    if not isinstance(raw.get('identity'), str) or not re.fullmatch(r'[0-9a-f]{64}', raw['identity']):
        raise ValueError('Некорректный идентификатор копии')
    if type(raw.get('user')) is not int or raw['user'] < 0 or not isinstance(raw.get('changes'), list):
        raise ValueError('Некорректный пользователь или журнал')
    for change in raw['changes']:
        if not isinstance(change, dict) or not isinstance(change.get('package'), str) or not PACKAGE.fullmatch(change['package']):
            raise ValueError('Некорректное имя пакета в журнале')
        if type(change.get('original')) is not int or change['original'] not in (0, 1):
            raise ValueError('Некорректное исходное состояние')
    home = raw.get('original_home', '')
    if not isinstance(home, str) or home and not COMPONENT.fullmatch(home):
        raise ValueError('Некорректный исходный Home')
    if type(raw.get('home_attempted')) is not bool:
        raise ValueError('Некорректная запись Home')
    if 'home_compat' in raw:
        raw['home_compat'] = HomeChange.parse(raw['home_compat'])
    target = raw.get('home_target', '')
    if not isinstance(target, str) or target and not COMPONENT.fullmatch(target):
        raise ValueError('Некорректное целевое назначение Home')
    for key in ('home_roles_before', 'home_roles_target'):
        value = raw.get(key)
        if value is not None and (not isinstance(value, list) or len(value) > 1
                                  or any(not isinstance(name, str) or not PACKAGE.fullmatch(name) for name in value)):
            raise ValueError('Некорректная роль Home в копии')
    generation = raw.get('home_generation')
    if generation is not None and (not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f-]{36}', generation)):
        raise ValueError('Некорректное поколение установки в копии')
    return raw


def read_preset(path):
    if path.stat().st_size > 65536:
        raise ValueError('Файл выбора слишком большой')
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or raw.get('version') != 1 or not isinstance(raw.get('packages'), list) or not isinstance(raw.get('keep'), dict):
        raise ValueError('Неизвестный формат выбора')
    if any(not isinstance(p, str) or not PACKAGE.fullmatch(p) for p in raw['packages']):
        raise ValueError('Некорректное имя пакета в выборе')
    if any(k not in FEATURES or type(v) is not bool for k, v in raw['keep'].items()):
        raise ValueError('Некорректные функции в выборе')
    return raw


def packages_reenabled(adb, saved, path, keep):
    journal = read_restore(path)
    current = discover(adb, saved.serial)
    if current.identity != saved.identity or current.identity != journal['identity'] or current.user != journal['user']:
        raise ValueError('Эта копия относится к другому устройству или пользователю Android.')
    home = current.home.split('/')[0]
    _, available = candidates(current.props, current.installed, current.user_apps, home)
    previous = {entry['package'] for entry in journal['changes'] if entry.get('confirmed') is True}
    reenabled = (previous & current.installed) - current.disabled
    eligible = {package for package in reenabled
                if package in available and package not in current.protected_packages
                and package not in current.locked_home_packages and not protected(package, home)
                and not keep.intersection(available[package].features)}
    return current, eligible, reenabled - eligible


def restore(adb, device, path, progress=lambda text: None):
    journal = read_restore(path)
    current = discover(adb, device.serial)
    if current.identity != journal['identity'] or current.user != journal['user']:
        raise ValueError('Копия относится к другому устройству или пользователю')
    errors, preserved, restored = [], [], []
    preserve_native = False
    if 'home_compat' in journal:
        try:
            restore_compat(adb, current.user, journal['home_compat'], installed=PEACH.split('/')[0] in current.installed)
        except CompatibilityRestoreError as failure:
            errors.append(str(failure))
            preserve_native = failure.preserve_native
        except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
            errors.append('Совместимый Home: ' + str(failure))
            preserve_native = True
    for entry in reversed(journal['changes']):
        progress('Восстановление: ' + entry['package'])
        try:
            adb.shell('pm', 'default-state' if entry['original'] == 0 else 'enable',
                      '--user', current.user, entry['package'])
            restored.append(entry['package'])
        except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
            errors.append(entry['package'] + ': ' + str(failure))
    if journal['home_attempted'] and journal['original_home']:
        target = journal.get('home_target', PEACH)
        roles_changed, role_needs_restore = False, False
        expected_roles = journal.get('home_roles_target')
        if expected_roles is not None:
            try:
                roles = home_roles(adb, current.user, current.props.get('ro.build.version.sdk', ''))
                if roles is None:
                    roles_changed = True
                else:
                    original_roles = journal.get('home_roles_before')
                    roles_changed = list(roles) not in (expected_roles, original_roles)
                    role_needs_restore = list(roles) == expected_roles and expected_roles != original_roles
            except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
                errors.append('Проверка роли Home: ' + str(failure)); roles_changed = True
        else:
            # Legacy journals have no role snapshot. Still protect an explicit third-party
            # selection when an OEM resolver continues to report its high-priority stock Home.
            try:
                roles = home_roles(adb, current.user, current.props.get('ro.build.version.sdk', ''))
                if roles:
                    roles_changed = roles[0] not in (target.split('/')[0], journal['original_home'].split('/')[0])
                    role_needs_restore = roles[0] == target.split('/')[0] and target != journal['original_home']
            except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
                errors.append('Проверка роли Home: ' + str(failure)); roles_changed = True
        if journal.get('home_generation') and PEACH.split('/')[0] in current.installed:
            try:
                if bridge(adb, current.user).install_generation != journal['home_generation']: preserve_native = True
            except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
                errors.append('Проверка поколения Home: ' + str(failure)); preserve_native = True
        if preserve_native or roles_changed or current.home not in (target, journal['original_home']):
            preserved.append('Home изменён после установки; новое назначение сохранено.')
        elif current.home == target or role_needs_restore:
            try:
                adb.shell('cmd', 'package', 'set-home-activity', '--user', current.user, journal['original_home'])
                observed = component(adb.shell('cmd', 'package', 'resolve-activity', '--brief', '--user', current.user,
                                              '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.HOME'))
                if observed != journal['original_home']:
                    errors.append('Прошивка не подтвердила исходное назначение Home.')
                original_roles = journal.get('home_roles_before')
                if original_roles and home_roles(adb, current.user, current.props.get('ro.build.version.sdk', '')) != tuple(original_roles):
                    errors.append('Прошивка не подтвердила исходную роль Home.')
            except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
                errors.append('Штатный Home: ' + str(failure))
    try:
        disabled = packages(adb.shell('pm', 'list', 'packages', '-d', '--user', current.user))
        for entry in journal['changes']:
            if entry['package'] in disabled:
                errors.append('Не восстановлен пакет ' + entry['package'])
                if entry['package'] in restored: restored.remove(entry['package'])
    except (RuntimeError, ValueError, TimeoutError, OSError) as failure:
        errors.append('Проверка пакетов: ' + str(failure))
    report = path.with_name('restore-result.json')
    save_json(report, {'version': 1, 'restored': restored, 'preserved': preserved, 'errors': errors})
    if errors or preserved:
        raise RuntimeError('Выполнены независимые шаги восстановления.\n' + '\n'.join(errors + preserved)
                           + '\nПодробности: ' + str(report))
    return path
