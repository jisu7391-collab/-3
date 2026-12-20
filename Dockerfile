FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
# python:3.12-slim 에는 libatomic1 이 없어 playwright 드라이버(node)가 실행되지 않는다.
# chromium 시스템 라이브러리(의존성)는 playwright install --with-deps 가 설치한다.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && python -m playwright install --with-deps chromium

COPY kkomi_db.py /app/kkomi_db.py
COPY app.py /app/app.py
COPY agent_engine.py /app/agent_engine.py
COPY browser_agent.py /app/browser_agent.py
COPY bridge_relay.py /app/bridge_relay.py
COPY web /app/web

# Hugging Face Spaces 는 7860 포트를 기대하고, Render 같은 호스팅은 $PORT 를 준다.
# 둘 다 같은 이미지로 동작하도록 PORT 를 받아 쓴다.
ENV PORT=7860
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
EXPOSE 7860

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860}"]
