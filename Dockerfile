# 巡天光谱 FITS 通道裁切服务 —— 仅依赖 Python 3.11 标准库
FROM python:3.11-slim

# 运行期不写字节码、日志直接输出；数据目录与端口可由环境变量覆盖。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    DATA_DIR=/app/data

WORKDIR /app

# 服务代码与随页面附带的交叠引用样表（运行时 Compose 会把宿主 ./data
# 以只读方式挂载到 /data 并通过 DATA_DIR=/data 覆盖默认目录）。
COPY app/ /app/app/
COPY data/ /app/data/

EXPOSE 8000

# 容器内直接运行；-I 隔离用户站点与 PYTHON* 环境，代码目录仍在 sys.path[0]。
CMD ["python", "-I", "/app/app/server.py"]
