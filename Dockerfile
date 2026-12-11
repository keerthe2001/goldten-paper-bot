# Hugging Face Space (Docker, free CPU): bot + dashboard in one container on port 7860.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Asia/Kolkata
RUN useradd -m -u 1000 user
WORKDIR /home/user/app
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user . .
RUN mkdir -p data logs secrets && chown -R user:user /home/user/app
USER user
EXPOSE 7860
CMD ["bash", "deploy/hf_start.sh"]
