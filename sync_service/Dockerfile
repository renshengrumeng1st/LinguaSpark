FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY sync_service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY learning_assistant/__init__.py ./learning_assistant/__init__.py
COPY learning_assistant/domain ./learning_assistant/domain
COPY sync_service ./sync_service
USER 65532:65532
EXPOSE 8000
CMD ["uvicorn", "sync_service.app:create_production_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
