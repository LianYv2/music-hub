FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    DASHBOARD_HOST=0.0.0.0 \
    DASHBOARD_PORT=9528
EXPOSE 9528
CMD ["python", "dashboard.py"]