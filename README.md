# InnoMcModpack2

## Игроку

**Minecraft 1.21.1 · NeoForge 21.1.256 · Java 21**

### Установка сборки из архива релиза

1. Создайте профиль Minecraft 1.21.1 с **NeoForge 21.1.256**. В Prism Launcher версию NeoForge можно выбрать при создании инстанса. Для официального лаунчера используйте [установщик NeoForge](https://maven.neoforged.net/releases/net/neoforged/neoforge/21.1.256/neoforge-21.1.256-installer.jar) и выберите **Install client**.
2. В [Releases](https://github.com/necr0manth/InnoMcModpack2/releases) скачайте `client-pack.zip` из **Assets** нужного релиза.
3. Распакуйте содержимое архива в `.minecraft` выбранного профиля. В Prism это каталог Minecraft конкретного инстанса. Папки `mods/`, `config/` и `kubejs/` должны оказаться прямо в каталоге игры. Для чистой установки используйте отдельный профиль, чтобы старые JAR из другой сборки не остались в `mods/`.
4. Запустите профиль NeoForge. Для игры на сервере добавьте `mods.innomc.ru` в списке серверов.

### Установка сборки через AutoModpack

1. Создайте профиль с теми же версиями Minecraft, NeoForge и Java. Положите [AutoModpack 5.0.0-rc.7](https://github.com/Skidamek/AutoModpack/releases/tag/v5.0.0-rc.7) в `mods/`.
2. Запустите игру, подключитесь к `mods.innomc.ru` и подтвердите загрузку сборки. После загрузки перезапустите игру, если AutoModpack попросит, и снова подключитесь к серверу.
3. После первого подключения AutoModpack запоминает пакет. При доступном сервере он синхронизирует файлы. В клиентском конфиге из релиза также включена проверка обновлений при старте. Если первая загрузка через сервер не проходит, используйте архив релиза.

## Разработчику

Запускайте команды из корня проекта.

```sh
python3 -m pip install -r requirements-build.txt
python3 build_pack.py          # build/client и build/server
python3 build_pack.py client   # только клиент
python3 build_pack.py server   # только сервер
python3 build_pack.py client -o /путь/к/клиенту
```

Сборщик копирует локальные файлы из корня проекта с учётом корневого и вложенных `.gitignore`, затем `.packignore`. Для серверной сборки также действует `.client_files`. Git используется только для необязательной загрузки LFS-объектов. Каталог результата очищается перед копированием. `-o` действует при сборке одной стороны.

| Куда нужен файл | Где хранить |
| --- | --- |
| Клиент и сервер | По нужному пути в корне. Действуют `.gitignore` и `.packignore`. |
| Только клиент | В корне. Добавьте исключение для сервера в `.client_files`. |
| Только сервер | В `server_pack/`. На сервере его содержимое накладывается поверх общей сборки. |
| Только для репозитория | Добавьте путь в `.packignore`. |

Во всех трёх файлах используется [синтаксис `.gitignore`](https://git-scm.com/docs/gitignore). В клиентскую сборку входит `automodpack/client.conf`. Серверный `automodpack/` администратор настраивает отдельно.

Default Options читает `config/defaultoptions/keybindings.txt` на клиенте и использует его для ещё не сохранённых назначений. Для настройки сборки меняйте этот файл. Личный `options.txt` исключён из поставки.

Чтобы AutoModpack не перезаписывал локальные `kubejs/` и `config/`, выберите **Сетевая игра → Modpacks → InnoMcModpack2 → Stop syncing** в рабочем инстансе. Возобновить синхронизацию можно через **Resume syncing**. При закрытой игре тот же переключатель доступен как `detached` в `automodpack/client/active-state.json`. Настройка `update-selected-modpack-on-launch: false` отключает только проверку при старте.

## Администратору

**Build Modpack** публикует `client-pack` и `server-pack`. Тег `v*` добавляет их ZIP-архивы в GitHub Release.

Деплой работает через Wings SFTP в Tailscale на `main` и `develop`. `verify` читает манифесты и показывает план. `smart` выкладывает изменения, `full` отправляет все управляемые файлы. Оба режима проверяют SHA256 перед атомарной заменой и удаляют устаревшие файлы по предыдущим манифестам. Серверные файлы попадают в `SFTP_TARGET_DIR`, клиентские — в `SFTP_TARGET_DIR/automodpack/host-modpack/main`.

| Команда из корня репозитория | Назначение |
| --- | --- |
| `gh workflow run deploy_sftp.yml --ref main -f deploy_type=verify` | Проверить подключение и план без записи |
| `gh workflow run deploy_sftp.yml --ref main -f deploy_type=smart` | Применить изменения; `full` переотправляет сборку |
| `gh workflow run sftp_diagnostics.yml --ref main` | Проверить чтение манифестов и передачу на временных файлах |
| `gh workflow run update_configs.yml --ref main` | Слить значения из `defaultconfigs` с существующими настройками мира |
| `gh run watch --exit-status` | Дождаться результата запуска |

Команды поддерживают `--ref develop`. `deploy_rsync.yml` сохранён как второй ручной вход в тот же SFTP-деплой.

- Actions secrets `SFTP_HOST`, `SFTP_PORT`, `SFTP_USERNAME`, `SFTP_PASSWORD` задают приватный адрес, порт и учётные данные Wings.
- Actions variable `SFTP_HOST_KEY` содержит проверенный публичный ключ Wings в формате `ssh-ed25519 AAAA…`. `SFTP_TARGET_DIR` задаёт каталог, по умолчанию `/` видимого SFTP-дерева.
- `TS_DEPLOY_MAIN_CLIENT_ID`, `TS_DEPLOY_MAIN_AUDIENCE`, `TS_DEPLOY_DEVELOP_CLIENT_ID`, `TS_DEPLOY_DEVELOP_AUDIENCE` — значения двух Tailscale OIDC-идентификаций. Для каждой используется точный GitHub subject своей ветки и `auth_keys` Write только для `tag:innomc-modpack2-deploy`.

Tailscale OIDC issuer — `https://token.actions.githubusercontent.com`. Для каждой ветки используйте immutable subject `repo:necr0manth@100145032/InnoMcModpack2@1316339251:ref:refs/heads/<branch>` и отдельный точный claim `job_workflow_ref` со значением `necr0manth/InnoMcModpack2/.github/workflows/private_sftp.yml@refs/heads/<branch>`. Подставьте `main` или `develop`.

Сервер использует Minecraft **1.21.1**, NeoForge **21.1.256** и Java **21**. [Пример AutoModpack](deployment/automodpack-server.conf.example) хранится рядом с проектом. Рабочий `automodpack/server.conf` и служебные файлы AutoModpack обслуживает администратор. В режиме `HOLEPUNCH` пустой `advertised-endpoint-host` и порт `-1` используют параметры Minecraft-соединения. `mods.innomc.ru` — SRV-имя для входа. При `validate-secrets: false` пакет доступен по его endpoint.

После выкладки выполните `/automodpack generate` или перезапустите сервер. Для ручных изменений `server.conf` используйте `/automodpack config reload`. После изменения сетевых параметров используйте `/automodpack host restart`.

`config/`, `defaultconfigs/` и `kubejs/` синхронизируются с опубликованной версией. Помеченные `editable` JAR сохраняют локальные изменения клиента до публикации новой версии файла. Обновлённые JAR применяются после перезапуска игры.
