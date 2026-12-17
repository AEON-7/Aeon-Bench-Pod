# Persistent realm-audio HTTP service backed by ACE Music V1 Flash.
# Expects ACE Music V1 Flash weights mounted at /w/models/ace and source/deps at /w/ace-src + /w/pyace.
FROM vllm/vllm-openai:v0.35.0

WORKDIR /app
COPY services/realm-audio/realm_audio_server.py /app/realm_audio_server.py
COPY services/realm-audio/realm_audio_cli.py /usr/local/bin/realm-audio
RUN chmod +x /app/realm_audio_server.py /usr/local/bin/realm-audio

ENV PYTHONPATH=/w/pyace:/w/ace-src
ENV HF_HUB_OFFLINE=1
ENV ACE_MODELS_DIR=/w/models/ace
ENV ACE_OUT_DIR=/w/out/realm_audio_service
ENV ACE_HOST=0.0.0.0
ENV ACE_PORT=18610

EXPOSE 18610
ENTRYPOINT ["python3", "/app/realm_audio_server.py"]
