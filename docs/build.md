# Build from source / Сборка из исходников

## English

Use **JDK 17**, **Android SDK Platform 34**, **Build Tools 34.0.0**, and the bundled **Gradle 8.9** wrapper. Set `JAVA_HOME` and `ANDROID_HOME`.

```sh
cd launcher
./gradlew --no-daemon testReleaseUnitTest lintRelease assembleRelease
```

On Windows, use `gradlew.bat`. The APK is written to `launcher/app/build/outputs/apk/release/app-release.apk`.

Release APKs currently use the project's original local debug signing certificate for update compatibility. **The private signing key is not in this repository.** A self-built APK signed with another key cannot update an installed release. Set `ANDROID_USER_HOME` to the directory containing your original `debug.keystore` only if you already have that key.

### Optional firmware builds

Append `-PbootListing=true` for Hisense Launch Management. This registers an empty boot receiver so the user can allow background starts in Device Assistant. For Xiaomi MFTP0 standby issues, use `-PlauncherProcessName=:home` to run the application in a private process. Both options are off by default. These are build options, not switches in the PC installer.

## Русский

Нужны **JDK 17**, **Android SDK Platform 34**, **Build Tools 34.0.0**. Wrapper использует **Gradle 8.9**. Задайте `JAVA_HOME` и `ANDROID_HOME`.

```sh
cd launcher
./gradlew --no-daemon testReleaseUnitTest lintRelease assembleRelease
```

В Windows используйте `gradlew.bat`. APK: `launcher/app/build/outputs/apk/release/app-release.apk`.

Готовые релизы сохраняют исходный локальный debug-сертификат проекта для совместимости обновлений. **Приватный ключ в репозиторий не включён.** Сборка с другим ключом не установится поверх релиза. Только если исходный ключ уже есть у вас, задайте `ANDROID_USER_HOME` на каталог с этим `debug.keystore`.

[README](../README.md) · [README на русском](../README.ru.md)

### Сборки для отдельных прошивок

Для Hisense добавьте к команде Gradle `-PbootListing=true`. Пустой обработчик загрузки позволяет выбрать лаунчер в списке автозапуска Device Assistant. Сам обработчик не открывает главный экран. Для Xiaomi MFTP0 с выгрузкой лаунчера во сне добавьте `-PlauncherProcessName=:home`. Приложение запустится в отдельном процессе с именем, оканчивающимся на `:home`. Оба параметра по умолчанию выключены и задаются при сборке APK.
