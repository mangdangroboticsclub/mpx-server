```bash
# 1. Copy mpx-server somewhere
# 2. Set just these in .env:
# Gateway auth token (uses gateway.auth.token from config if unset)
GATEWAY_TOKEN=<your_gateway_auth_token>
MPX_DEV_AES_KEY_HEX=<robot_key>
MPX_DEV_ROBOT_UUID=<robot_uuid>

# 3. Start the stack
docker compose up --build -d

# 4. Install host services
sudo cp mpx-host-listener.service /etc/systemd/system/
sudo cp mpx-robot-responder.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mpx-host-listener mpx-robot-responder
```