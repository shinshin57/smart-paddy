# Raspberry Pi への設置手順

Raspberry Pi Zero 2W（Raspberry Pi OS）で、`app.py` と `start_tunnel.sh` を常に動かすための手順です。
以下では、リポジトリを `~/line_gate` に置く前提で書いています。

## 1. Python の準備
```bash
sudo apt install -y python3-gpiozero python3-lgpio
cd ~/line_gate
python3 -m venv --system-site-packages .venv   # gpiozero / lgpio を OS 側から使うため
.venv/bin/pip install -r requirements.txt
sudo usermod -aG gpio $USER                     # GPIO を使う権限。設定後にログインし直す
```

## 2. 設定ファイル（env.sh）
```bash
cp env.sh.example env.sh
nano env.sh          # 値を書き込む
chmod 600 env.sh     # 自分以外が読めないようにする
```
`ADMIN_TOKEN` が空のままだと `app.py` は起動しません（推測されやすい管理用URLを公開しないため）。

## 3. Cloudflare Tunnel（お試し版）
`cloudflared` を Raspberry Pi 用（armhf / arm64）に入れておきます。お試し版（Quick Tunnel）はアカウントも認証ファイルも不要です。
`start_tunnel.sh` が起動のたびに新しい URL を受け取り、LINE の Webhook URL を自動で登録し直します。

## 4. 常に動かす（systemd）
`line-gate.service`（app.py）と `line-tunnel.service`（start_tunnel.sh）の例が、このフォルダにあります。`<ユーザー名>` を自分のユーザー名に置き換えてから置きます。
line-gate.service は `bash -c 'source ./env.sh && ...'` で env.sh を読み込むので、env.sh の必須の行には `export` を付けます。
```bash
sed "s/<ユーザー名>/$USER/g" line-gate.service.example | sudo tee /etc/systemd/system/line-gate.service
sed "s/<ユーザー名>/$USER/g" line-tunnel.service.example | sudo tee /etc/systemd/system/line-tunnel.service
sudo systemctl daemon-reload
sudo systemctl enable --now line-gate line-tunnel
systemctl status line-gate line-tunnel --no-pager
```

## 5. Wi-Fi の省電力をオフにする（LINE の反応を速くするため）
Pi Zero 2W は Wi-Fi の省電力が働くと、外からの通信を受け取るのが遅れることがあります。
```bash
sudo cp wifi-powersave-off.conf /etc/NetworkManager/conf.d/
sudo systemctl restart NetworkManager
iw dev wlan0 get power_save      # 「Power save: off」になれば OK
```

## 6. LINE からのシャットダウンを許可する（任意）
LINE で「シャットダウン」→「シャットダウン実行」と送ると、水門を閉じてから Pi の電源を切ります。そのために `shutdown -h now` だけをパスワードなしで許可します。
```bash
sudo visudo -f /etc/sudoers.d/riceflow-shutdown   # riceflow-shutdown.sudoers.example の内容を書く
```

## よく使うコマンド
```bash
systemctl status line-gate line-tunnel --no-pager          # 状態
sudo journalctl -u line-gate -f                             # ログ
sudo journalctl -u line-tunnel --no-pager | grep Webhook    # 登録された Webhook URL
sudo systemctl restart line-gate                            # app.py を書き換えたあと
```
