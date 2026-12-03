FROM python:3.12-slim
WORKDIR /app
COPY dq_agent.py .
ENTRYPOINT ["python3","dq_agent.py"]
