# Material Agent Service 镜像打包说明

这个目录只负责把当前 Agent 服务打成 Docker 镜像。它不会把你本机的 conda 环境 `flash_attn_env` 原样复制进镜像，因为 conda 环境通常包含很多调试包、缓存和深度学习依赖，镜像会非常大，也不利于部署。

当前项目自己的运行依赖只有 FastAPI、OpenAI SDK、Pydantic、Uvicorn 等服务端依赖，所以默认生成的是轻量 CPU 服务镜像。模型服务、提供 `/api/v1/searchMaterialDocs` 的资料检索服务、CUDA、torch、flash-attn、FAISS、本地模型文件建议作为单独服务部署，然后本服务通过 HTTP 调用它们。

## 文件说明

- `Dockerfile`：定义镜像里安装什么、复制哪些代码、容器启动什么命令。
- `build_image.sh`：一键构建脚本，平时优先执行这个脚本。
- `../.dockerignore`：Docker 构建时忽略本地文件，例如 `.env`、日志、缓存、runtime 会话和测试目录。这个文件必须放在项目根目录，不能移进本目录。

## 第一次使用前

确认 Docker 已经安装并且服务正在运行：

```bash
docker version
```

如果这里提示没有权限访问 `/var/run/docker.sock`，需要把当前用户加入 docker 组，或用有 Docker 权限的终端执行构建。

## 最常用的构建命令

在项目根目录执行：

```bash
docker-package/build_image.sh
```

脚本会自动读取 `pyproject.toml` 里的版本号。例如当前版本是 `0.6.0`，默认生成：

```text
material-agent-service:0.6.0
```

## 构建并做启动检查

推荐第一次打包时执行：

```bash
docker-package/build_image.sh --smoke-test
```

`--smoke-test` 会临时启动一个容器，并在容器内部访问：

```text
http://127.0.0.1:8090/health/live
```

检查通过后，临时容器会自动删除。

## 指定镜像名称或版本

```bash
docker-package/build_image.sh --tag material-agent-service:0.6.0
```

如果要推送到私有镜像仓库，tag 通常要带仓库地址：

```bash
docker-package/build_image.sh --tag registry.example.com/material-agent-service:0.6.0
```

## 导出离线部署包

如果目标服务器不能直接访问镜像仓库，可以导出 tar 包：

```bash
docker-package/build_image.sh --tag material-agent-service:0.6.0 --save material-agent-service-0.6.0.tar
```

把 tar 包传到服务器后，在服务器上导入：

```bash
docker load -i material-agent-service-0.6.0.tar
```

## 推送到镜像仓库

先登录镜像仓库：

```bash
docker login registry.example.com
```

再构建并推送：

```bash
docker-package/build_image.sh --tag registry.example.com/material-agent-service:0.6.0 --push
```

## 运行容器

### 本机联调：Agent 容器访问宿主机资料检索服务

如果物料资料检索服务启动在宿主机，例如：

```text
http://127.0.0.1:8080/api/v1/searchMaterialDocs
```

先准备宿主机日志目录，并把目录属主改成镜像内 `app` 用户对应的 UID/GID：

```bash
mkdir -p log
APP_UID="$(docker run --rm --entrypoint id material-agent-service:0.6.0 -u)"
APP_GID="$(docker run --rm --entrypoint id material-agent-service:0.6.0 -g)"
sudo chown -R "${APP_UID}:${APP_GID}" log
```

推荐 Linux 环境使用 host 网络启动 Agent 容器：

```bash
docker run --rm \
  --network host \
  --env-file .env \
  -v material-agent-runtime:/app/runtime \
  -v "$(pwd)/log:/app/log" \
  material-agent-service:0.6.0
```

此时 `.env` 可以继续使用宿主机地址：

```dotenv
MATERIAL_API_BASE_URL=http://127.0.0.1:8080
MATERIAL_SEARCH_API_PATH=/api/v1/searchMaterialDocs
```

参数含义：

- `--network host`：让容器共享宿主机网络；容器内访问 `127.0.0.1:8080` 就是访问宿主机的资料检索服务。
- `--env-file .env`：把项目配置传进容器。
- `-v material-agent-runtime:/app/runtime`：把会话数据放到 Docker volume，容器删除后数据仍保留。
- `-v "$(pwd)/log:/app/log"`：把容器内日志目录挂载到当前项目的 `log/`，便于在宿主机直接查看日志文件。
- `material-agent-service:0.6.0`：要运行的镜像。

使用 host 网络时不需要 `-p 8090:8090`；Agent 会直接监听宿主机的 8090 端口。

启动后可以检查：

```bash
curl http://127.0.0.1:8090/health/live
```

### Bridge 网络：通过宿主机网关访问资料检索服务

如果不能使用 `--network host`，可以保留端口映射，并把宿主机映射为 `host.docker.internal`：

```bash
docker run --rm \
  -p 8090:8090 \
  --add-host=host.docker.internal:host-gateway \
  --env-file .env \
  -v material-agent-runtime:/app/runtime \
  -v "$(pwd)/log:/app/log" \
  material-agent-service:0.6.0
```

对应 `.env` 需要改成：

```dotenv
MATERIAL_API_BASE_URL=http://host.docker.internal:8080
MATERIAL_SEARCH_API_PATH=/api/v1/searchMaterialDocs
```

这种模式下，宿主机上的物料资料检索服务建议监听 `0.0.0.0:8080`，不要只监听 `127.0.0.1:8080`。

### 后台运行

本机联调推荐的后台命令：

```bash
docker stop material-agent-service
docker rm material-agent-service
docker run -d \
  --name material-agent-service \
  --network host \
  --env-file .env \
  -v material-agent-runtime:/app/runtime \
  -v "$(pwd)/log:/app/log" \
  material-agent-service:0.6.0
```

```bash
docker run -d  --network host  --name material-agent-service  --env-file .env   -v material-agent-runtime:/app/runtime   -v "$(pwd)/log:/app/log"   material-agent-service:0.7.0
```

如果使用 bridge 网络，则后台命令为：

```bash
docker stop material-agent-service
docker rm material-agent-service
docker run -d \
  --name material-agent-service \
  -p 8090:8090 \
  --add-host=host.docker.internal:host-gateway \
  --env-file .env \
  -v material-agent-runtime:/app/runtime \
  -v "$(pwd)/log:/app/log" \
  material-agent-service:0.6.0
```

### 日志挂载与查看

容器内工作目录是 `/app`，`.env` 默认配置：

```dotenv
LOG_FILE_PATH=./log/material_agent.log
LOG_IMPORTANT_FILE_PATH=./log/material_agent_important.log
LOG_DETAIL_FILE_PATH=./log/material_agent_detail.log
```

因此日志实际写入容器内 `/app/log`。如果启动容器时没有挂载日志目录，日志仍会在容器内部生成，但宿主机项目的 `log/` 不会更新；容器删除后内部日志也会丢失。

推荐在项目根目录启动容器，并保留：

```bash
-v "$(pwd)/log:/app/log"
```

如果启动时报：

```text
PermissionError: [Errno 13] Permission denied: '/app/log/material_agent.log'
```

说明宿主机 `log/` 目录已经挂载进容器，但容器内运行服务的 `app` 用户没有写权限。执行：

```bash
mkdir -p log
APP_UID="$(docker run --rm --entrypoint id material-agent-service:0.6.0 -u)"
APP_GID="$(docker run --rm --entrypoint id material-agent-service:0.6.0 -g)"
sudo chown -R "${APP_UID}:${APP_GID}" log
```

然后重新启动容器。临时本地联调也可以使用 `chmod` 放开目录写权限：

```bash
mkdir -p log
chmod 777 log
```

`chmod 777` 只建议在单机联调时使用；共享服务器或生产环境应优先使用上面的 `chown` 方式。

如果容器已经启动但没有挂载日志，可以临时查看控制台日志：

```bash
docker logs -f material-agent-service
```

或进入容器查看内部文件：

```bash
docker exec -it material-agent-service sh
ls -lh /app/log
```

## 关于物料资料检索服务

Agent 服务只通过 HTTP 调用外部物料资料检索服务，镜像保持轻量。新 Agent 主路径只要求该服务提供 `/api/v1/searchMaterialDocs` evidence contract。

当前镜像不会自动包含原物料项目、CUDA、torch、flash-attn、FAISS 或本地模型文件。这些依赖应由独立的资料检索 API 服务承载。

## 常见问题

### 为什么不直接打包 conda 的 flash_attn_env？

因为它通常包含很多当前服务不需要的包，镜像会变大，启动和分发都会更慢。更稳的方式是只安装 `requirements.txt` 里声明的运行依赖。

### Dockerfile 为什么在这个目录，但命令还要在项目根目录执行？

因为 Docker 构建需要读取项目代码、`requirements.txt`、`pyproject.toml` 和 `.dockerignore`。脚本会自动切到项目根目录，所以你从项目根目录或从其他目录执行都可以。

### 修改代码后需要重新打包吗？

需要。代码已经复制进镜像，修改 Python 文件后要重新执行：

```bash
docker-package/build_image.sh
```

### 修改 .env 后需要重新打包吗？

通常不需要。`.env` 是容器启动时通过 `--env-file` 传入的，不会被打进镜像。

### 如何看镜像大小？

```bash
docker images material-agent-service
```
