# 高千穂峡貸しボート 搜票程式

每 **1 分鐘**搜尋 **12/20 11:30～16:00**、**12/21 08:30～14:00** 的時段，有人取消、出現「残N艇」就寄 Email 通知。
只讀取公開的票況，不會自動下訂、不會碰付款。

## 設定（只需一次）

1. 專案設為 **Public**（公開專案的 GitHub Actions 免費）
2. Settings → Secrets and variables → Actions → New repository secret：

| Name | 內容 |
|---|---|
| `GMAIL_USER` | 寄信用的 Gmail |
| `GMAIL_APP_PASSWORD` | Gmail 的 16 碼應用程式密碼 |
| `MAIL_TO` | 收通知的信箱（可省略，預設寄給自己） |

3. Actions → 高千穂ボート搜票 → Run workflow（勾測試模式）→ 應收到「測試成功」的信

之後每小時會自動啟動，每次連續搜尋約 5 小時 50 分（每分鐘一次），到 12/19 自動停止。

## 修改日期 / 時段
`.github/workflows/monitor.yml`：
```yaml
SEARCH: '2026-12-20 11:30-16:00;2026-12-21 08:30-14:00' 
```

## 訂到之後
Actions → 左邊點這個 workflow → 右上「…」→ **Disable workflow**。
