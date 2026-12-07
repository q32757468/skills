---
name: host-browser-connect
description: 使用 agent-browser 连接宿主机浏览器。仅在用户明确要求连接宿主机浏览器时使用；普通浏览器操作禁止使用此 skill，应直接使用 agent-browser。
---

# 宿主机浏览器连接

仅在用户明确要求使用 `agent-browser` 连接宿主机浏览器时使用。普通浏览器操作直接使用 `agent-browser`，不要使用此 skill。

## 连接

1. 使用用户指定的固定 session。
2. 先获取 IP：

```bash
getent hosts host.docker.internal
```

3. 直接连接，不使用 `http://`、`curl`、长连接或本地中继。端口使用 `<PORT>`，当前场景默认 `9223`：

```bash
agent-browser --session <SESSION> connect ws://<IP>:<PORT>/devtools/browser
```

记录每次尝试的开始时间、结束时间和结果。

授权阶段出现以下任一情况，立即停止：

- 握手超时；
- 授权未完成；
- 授权弹窗消失或未点到。

不要继续 snapshot、打开页面、重试、换方法或探测。

## 失败清理

只关闭本次失败尝试产生的连接和后台进程，不得关闭已成功复用的 session：

```bash
agent-browser --session <SESSION> close
```

清理后只回复：

```text
连接超时/未完成授权，已停止。请确认对应端口的服务已启动，并确认是否完成授权；完成后回复“好了”，我再重试。
```

然后等待，不做其他操作。

## 重试

只有用户明确回复“好了”或“继续”后，才重试一次。若仍失败，再次清理本次重试资源、停止并告知，禁止自动循环重试。

## 成功后

连接成功后，后续所有操作复用同一 session，不要重新连接：

```bash
agent-browser --session <SESSION> <命令>
```
