# Kubernetes

Helm-чарт: `deploy/helm/rubens-atelier`. Все настройки с комментариями: `values.yaml` в нём же.

## Что нужно от кластера

- Kubernetes 1.33+ и containerd 2+ (или CRI-O с поддержкой user namespaces), ядро Linux 6.3+. Это требования песочницы агента, а не самого приложения.
- StorageClass для тома воркера. Том с user namespaces должен поддерживать idmapped mounts; многие NFS их не поддерживают.
- Postgres и Redis. Для пробы их поднимет сам чарт, для работы берите управляемые.
- CNI, который применяет NetworkPolicy. Иначе политики чарта молча не действуют.
- Доступ наружу: GitHub, API провайдера модели, реестры пакетов.

## Проба

```bash
helm install atelier deploy/helm/rubens-atelier -n atelier --create-namespace \
  -f deploy/helm/rubens-atelier/ci/bundled-values.yaml \
  --set image.tag=<версия> --set secrets.ANTHROPIC_API_KEY=... --set secrets.HARNESS_GITHUB_TOKEN=...
helm -n atelier test atelier --logs     # Redis, Postgres и песочница
kubectl -n atelier port-forward svc/atelier-rubens-atelier 8000:8000
```

Доска: http://localhost:8000/board, токен `local-trial-token`. Пароли в этом файле общеизвестны, только для пробы.

## Рабочая установка

Секрет с переменными окружения создаёте вы (вручную, через External Secrets и т. п.):

```bash
kubectl create namespace atelier
kubectl -n atelier create secret generic atelier-secrets \
  --from-literal=HARNESS_API_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=ANTHROPIC_API_KEY=... \
  --from-literal=HARNESS_GITHUB_TOKEN=... \
  --from-literal=HARNESS_DATABASE_URL='postgresql+asyncpg://user:password@host:5432/harness' \
  --from-literal=HARNESS_REDIS_URL='rediss://:password@host:6379/0'
```

```yaml
# values.yaml
existingSecret: atelier-secrets
ingress:
  enabled: true
  className: nginx
  host: atelier.example.com
  tlsSecretName: atelier-tls
  annotations:
    nginx.ingress.kubernetes.io/proxy-buffering: "off"      # доска получает события через SSE
    nginx.ingress.kubernetes.io/proxy-read-timeout: "3600"
```

```bash
helm upgrade --install atelier oci://ghcr.io/designeng/charts/rubens-atelier --version <версия> \
  -n atelier --create-namespace -f values.yaml
```

Образ и чарт публикует `.github/workflows/release.yml` по тегу `v*` (`make release`). Для приватного пакета GHCR задайте `imagePullSecrets`. После изменения своего секрета перезапустите поды: `kubectl -n atelier rollout restart deploy,sts`.

## Песочница агента

Bash агента работает в bubblewrap. В Kubernetes для этого поду воркера нужны `hostUsers: false`, `procMount: Unmasked` и свой seccomp-профиль на узле. Чарт задаёт всё это сам, кроме файла профиля. Его кладут на узел одним из способов:

- `worker.sandbox.installProfile: true`: DaemonSet чарта копирует файл в `/var/lib/kubelet/seccomp` (нужен `hostPath`);
- администратор раскладывает `files/seccomp-worker.json` сам, путь задаёт `worker.sandbox.localhostProfile`.

Пока файла нет, воркер стоит в `CreateContainerError`.

Pod Security: `procMount: Unmasked` и `hostPath` могут не пройти уровни `baseline` и `restricted`. Тогда для namespace нужен уровень `privileged` или исключение. Привилегированных контейнеров в чарте нет.

На узлах с AppArmor (Ubuntu) стандартный профиль может запретить монтирование: задайте `worker.sandbox.appArmorProfile: Unconfined`. На узлах с Ubuntu 24.04 и новее нужен ещё профиль для bubblewrap: команды установки в [docker/apparmor-bwrap](../docker/apparmor-bwrap).

Работает ли песочница, показывают `helm test`, поле `sandbox` в `/healthz` и предупреждение на доске. `worker.sandbox.enabled: false` её отключает, и тогда Bash агента читает секреты воркера. Только для доверенных задач.

Профиль чарта генерируется из `docker/seccomp-worker.json`: `uv run python docker/oci_seccomp.py`. Исходный файл на узел класть нельзя: Kubernetes игнорирует его условия и разрешит лишние вызовы.

## Данные и обновления

- На томе воркера лежат клоны историй и сессии агентов, поэтому прерванный шаг продолжается после перезапуска пода. `helm uninstall` том не удаляет.
- Миграции выполняет Job, остальные поды ждут готовой схемы. Перед обновлением сделайте бэкап Postgres: обратных миграций при `helm rollback` нет.
- При остановке воркер до 10 минут ждёт работающих агентов (`worker.terminationGracePeriodSeconds`).

## Ограничения

- Воркер всегда один. Больше агентов: `worker.concurrency`, `HARNESS_MAX_AGENTS` и ресурсы пода.
- С томом `ReadWriteOnce` api живёт на узле воркера.
- Команды verify выполняются в поде воркера вне песочницы. Закройте агентам внутренние сети через `networkPolicy.workerBlockedCIDRs`, но не диапазон внешних Postgres и Redis.
- Вход по одному общему токену: SSO, ролей и аудита нет.
