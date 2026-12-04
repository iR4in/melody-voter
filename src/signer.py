"""signer: 网易云 weapi 加密签名 + 评分策略引擎（v3 适配新协议）"""
import base64
import codecs
import json
import random
import time
from typing import Dict, Tuple

from Crypto.Cipher import AES

from .utils import work_ref

PUB_KEY = "010001"
MODULUS = "00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725152b3ab17a876aea8a5aa76d2e417629ec4ee341f56135fccf695280104e0312ecbda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575cce10b424d813cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7"
IV = "0102030405060708"
AES_KEY = "0CoJUm6Qyw8W8jud"


def _add_to_16(text: str) -> bytes:
    """按 UTF-8 字节数填充到 16 的倍数（中文 3 字节，不能按字符数算）"""
    data = text.encode("utf-8")
    pad = 16 - len(data) % 16
    return data + bytes([pad] * pad)


def weapi_encrypt(data: dict) -> Dict[str, str]:
    """生成 weapi 请求的 params / encSecKey"""
    random_str = "".join(
        random.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        for _ in range(16)
    )

    def aes_encrypt(text: str, key: str) -> str:
        cipher = AES.new(key.encode("utf-8"), AES.MODE_CBC, IV.encode("utf-8"))
        return base64.b64encode(cipher.encrypt(_add_to_16(text))).decode("utf-8")

    # ensure_ascii=True：中文转义为 \uXXXX，避免编码长度与字符数不一致
    params = aes_encrypt(json.dumps(data, ensure_ascii=True), AES_KEY)
    params = aes_encrypt(params, random_str)

    rev = random_str[::-1]
    rs = int(codecs.encode(rev.encode("utf-8"), "hex_codec"), 16)
    enc = pow(rs, int(PUB_KEY, 16), int(MODULUS, 16))
    enc_sec_key = format(enc, "x").zfill(256)
    return {"params": params, "encSecKey": enc_sec_key}


class ScoreEngine:
    """
    评分策略引擎（对应 2026-09 机制改动）
    - weights: {1: x, 2: x, 3: x, 4: x, 5: x} 权重（百分比或权重值）
    - 精准分判定 = 评分与大众分误差≤0.5；大众分近似正态分布、众数落 3-4 区间
      → 默认对称正态权重（均值 3）：{1:5, 2:15, 3:60, 4:15, 5:5}，1/5 星压到极低。
      依据（2026-11-16）：4-5 星偏高策略实测 73 期精准率 21% → 74 期第 1 周 9%，
      整体偏高偏离大众分越来越远，改回中间为主、两端薄尾的正态形态。
    - 支持两档抖动：主流分 + 5% 概率贴近正态分布的评分，降低被风控识别为脚本
    """

    def __init__(self, weights: dict = None, jitter: bool = True):
        if weights is None:
            weights = {"1": 5, "2": 15, "3": 60, "4": 15, "5": 5}
        self.weights = {int(k): float(v) for k, v in weights.items()}
        self.jitter = jitter
        self._cache_norm()

    def _cache_norm(self):
        total = sum(self.weights.values())
        self._pool = []
        for score, weight in self.weights.items():
            self._pool.extend([score] * max(1, int(weight / total * 100)))
        # 兜底：若池子过小
        while len(self._pool) < 20:
            self._pool.extend(list(self.weights.keys()))

    def pick_score(self) -> int:
        score = random.choice(self._pool)
        if self.jitter and random.random() < 0.05:
            # 5% 概率改为 1-5 随机，避免长期分布过于一致
            score = random.randint(1, 5)
        return int(score)

    def tags_for(self, score: int) -> str:
        # 保持与原脚本一致的 tags 格式（如 5-A-1），后续可扩展为 "旋律/歌词" 小评分
        return f"{score}-A-1"

    def comment_for(self, pool: list) -> str:
        return random.choice(pool) if pool else ""


class Signer:
    def __init__(self, session, task_id: str, logger, config: dict, debug: bool = False):
        self.session = session
        self.task_id = task_id
        self.logger = logger
        self.config = config
        self.debug = debug
        self.sign_url = "https://interface.music.163.com/weapi/music/partner/work/evaluate"
        self.antispam_url = "https://interface.music.163.com/weapi/music/partner/custom/content/antispam"

    def _antispam_comment(self, comment: str, work_id, work_name: str = "") -> None:
        """乐评内容安审预检（Web 端 HAR 流程：先 antispam、后 evaluate）。

        实证（2026-11-13）：跳过预检直接 evaluate 时评论会被贴到歌曲页，
        但平台不建立合伙人任务评论记录（songCommentInfo.commentId=None），
        「每日完成打分歌曲的留言 +1/首（上限20分）」不记分；预检须在评分前进行。
        本方法任何失败都静默降级（仅告警），绝不影响评分主流程。
        """
        try:
            csrf = str(self.session.cookies.get("__csrf", ""))
            payload = {
                "type": "comment",
                "content": comment,
                "taskId": self.task_id,
                "workId": str(work_id),
                "csrf_token": csrf,
            }
            params = weapi_encrypt(payload)
            resp = self.session.post(
                url=f"{self.antispam_url}?csrf_token={csrf}",
                data=params,
                headers={"Referer": "https://mp.music.163.com/"},
                timeout=20,
            ).json()
            if resp.get("code") == 200:
                self.logger.debug(f'乐评预检通过「{work_name}」')
            else:
                self.logger.warning(
                    f'乐评预检未通过（不影响评分）: {resp.get("message", resp.get("msg", ""))}'
                )
        except Exception as e:
            self.logger.warning(f'乐评预检异常（不影响评分）: {e}')

    def sign(self, work: dict, is_extra: bool = False, extra_score: str = "{}") -> Tuple[bool, dict]:
        """
        评分并返回 (是否成功, 响应体)
        extra_score: 小评分维度 JSON 字符串，如 '{"2":4,"3":5}'（新协议必需）
        """
        # 日志用脱敏标识（默认 #id + "-"，MELODY_LOG_TITLES=1 才显示歌名）
        name, artist = work_ref(work)
        try:
            # 相邻评分的**唯一**一处在评分前等待。
            # 不要在 tasks 层再睡一次：两段 sleep 叠加会把配置窗口压成更窄的分布。
            #
            # 2026-12-03：等待形态从 U(15,20) 改为对数正态 + 长尾（src/pacing.py）。
            # 理由：均匀窗口的 log-σ 只有 0.086（机器区间 <0.2），改后会落在 0.5~0.7。
            pacing = self.config.get("_pacing")
            if pacing is not None and pacing.enabled:
                delay = pacing.interval()
                self.logger.debug(f"评分前等待 {delay:.1f}s（对数正态）")
            else:
                delay = random.uniform(
                    self.config.get("wait_time_min", 15),
                    self.config.get("wait_time_max", 20),
                )
                self.logger.debug(f"评分前等待 {delay:.1f}s（固定窗口）")
            time.sleep(delay)

            csrf = str(self.session.cookies.get("__csrf", ""))
            score = int(self.config["_pick_score_cb"]()) if callable(
                self.config.get("_pick_score_cb")
            ) else int(self.config.get("score", 5))
            tags = self.config["_tags_cb"](score) if callable(
                self.config.get("_tags_cb")
            ) else f"{score}-A-1"
            # 评论回调直接返回已选定的单条文案（main 层维护当日去重集合）
            comment = self.config["_comment_cb"]() if callable(
                self.config.get("_comment_cb")
            ) else None
            comment = comment or ""

            # 乐评预检必须在 evaluate 之前（详见 _antispam_comment 注释）
            if comment:
                self._antispam_comment(comment, work["id"], name)

            data = {
                "taskId": self.task_id,
                "workId": work["id"],
                "score": str(score),
                "tags": tags,
                "customTags": "[]",
                "comment": comment,
                # 真人不会每首都同步到云圈：默认 30% 概率（humanize.sync_yun_circle_prob）
                "syncYunCircle": "true" if (pacing is None or pacing.chance("sync_yun_circle_prob")) else "false",
                "syncComment": "true" if comment else "false",
                "extraScore": extra_score,
                "source": "mp-music-partner",
                "csrf_token": csrf,
            }
            if is_extra:
                data["extraResource"] = "true"

            params = weapi_encrypt(data)

            def _evaluate():
                # 网络异常重试一次（单次抖动不再直接烧掉 1 分 + 1 个名额）
                try:
                    return self.session.post(
                        url=f"{self.sign_url}?csrf_token={csrf}",
                        data=params,
                        headers={"Referer": "https://mp.music.163.com/"},
                        timeout=20,
                    ).json()
                except Exception as e:
                    self.logger.warning(
                        f"「{name}」evaluate 网络异常: {e}（5s 后重试一次）"
                    )
                    time.sleep(5)
                    return self.session.post(
                        url=f"{self.sign_url}?csrf_token={csrf}",
                        data=params,
                        headers={"Referer": "https://mp.music.163.com/"},
                        timeout=20,
                    ).json()

            # frequent 限流：有限重试（此前为无界递归，靠外层超时兜底）
            resp = None
            for attempt in range(1, 4):
                resp = _evaluate()
                if self.debug:
                    self.logger.debug(f"评分响应[{name}]: {resp}")

                code = resp.get("code")
                if code == 200:
                    self.logger.info(
                        f"「{name}」{artist} 评分完成：{score}分"
                    )
                    return True, resp
                msg = resp.get("message") or resp.get("msg") or "未知错误"
                if "频繁" in msg:
                    self.logger.warning(
                        f"频率限制，等待后重试（{attempt}/3）「{name}」"
                    )
                    time.sleep(random.uniform(30, 60))
                    continue
                if code == 405 and "资源状态异常" in msg:
                    self.logger.warning(f"「{name}」资源状态异常，跳过")
                    return False, resp
                # 今日配额已满（'今日没有更多可评定歌曲啦' 等 405）——整体跳过不重试
                if code == 405 and "没有更多" in str(msg):
                    self.logger.info("今日评分配额已满，停止本轮评分")
                    return False, resp
                self.logger.error(f"评分失败: {msg} (code={code})")
                return False, resp
            self.logger.error(f"「{name}」频繁限流重试 3 次仍失败，放弃")
            return False, resp
        except Exception as e:
            self.logger.error(f"「{name}」评分异常: {e}")
            return False, {"error": str(e)}