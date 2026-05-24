"""
跨系统智能工单根因分析 & 自动修复 Agent (PoC)
支持多 Agent 协作、长链推理、自动验证与修复。
"""

import json
import hashlib
import time
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple
from collections import defaultdict
from datetime import datetime, timedelta

# 尝试导入 OpenAI（可选，如果不设置 API Key 则使用模拟推理）
try:
    import openai
    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False
    print("OpenAI 库未安装，将使用模拟推理。如需 LLM 推理请运行: pip install openai")

# ======================= 配置 =======================
USE_REAL_LLM = False  # 改为 True 并设置 API Key 以使用真实 OpenAI
OPENAI_API_KEY = "your-api-key-here"  # 如果需要真实 LLM 请填写
MODEL_NAME = "gpt-3.5-turbo"

# 模拟的工单系统（仅用于记录）
class FakeTicketSystem:
    def __init__(self):
        self.tickets = []
    
    def create_ticket(self, title: str, description: str, evidence: str):
        ticket_id = len(self.tickets) + 1000
        self.tickets.append({
            "id": ticket_id,
            "title": title,
            "description": description,
            "evidence": evidence,
            "status": "pending_approval"
        })
        return ticket_id

# ======================= 事件定义 =======================
@dataclass
class Event:
    source: str          # 监控源: prometheus, elk, cloudwatch, change_control
    entity: str          # 主机名 / service / pod
    event_type: str      # alert, error_log, change, metric_spike
    timestamp: datetime
    message: str
    severity: str        # critical, high, medium, low
    metadata: Dict = field(default_factory=dict)

# ======================= Agent 1: 感知 Agent =======================
class PerceptionAgent:
    """模拟从多个监控源拉取事件"""
    
    def __init__(self):
        # 预置一些模拟事件（日常场景）
        self.mock_events = self._generate_mock_events()
    
    def _generate_mock_events(self) -> List[Event]:
        base = datetime.now() - timedelta(minutes=30)
        return [
            Event(
                source="change_control",
                entity="order-service",
                event_type="change",
                timestamp=base + timedelta(minutes=2),
                message="部署新版本 v2.3.0，修改了数据库连接池配置",
                severity="medium",
                metadata={"change_id": "CHG-123", "author": "deploy-bot"}
            ),
            Event(
                source="prometheus",
                entity="order-service",
                event_type="metric_spike",
                timestamp=base + timedelta(minutes=5),
                message="API 响应延迟 P99 从 200ms 飙升至 5.2s",
                severity="high",
                metadata={"metric": "http_request_duration_seconds", "value": 5.2}
            ),
            Event(
                source="elk",
                entity="order-service",
                event_type="error_log",
                timestamp=base + timedelta(minutes=7),
                message="Connection pool exhausted: timeout waiting for connection from pool",
                severity="critical",
                metadata={"log_file": "order-service.log", "thread": "http-nio-8080"}
            ),
            Event(
                source="prometheus",
                entity="payment-service",
                event_type="alert",
                timestamp=base + timedelta(minutes=10),
                message="High error rate: 15% of requests return 500",
                severity="critical",
                metadata={"error_rate": 0.15}
            ),
            # 无关的噪音事件
            Event(
                source="prometheus",
                entity="frontend-nginx",
                event_type="metric_spike",
                timestamp=base + timedelta(minutes=12),
                message="CPU usage 30% -> 35% (normal fluctuation)",
                severity="low",
                metadata={}
            ),
        ]
    
    def fetch_recent_events(self, since_minutes: int = 60) -> List[Event]:
        """获取过去 N 分钟的事件"""
        cutoff = datetime.now() - timedelta(minutes=since_minutes)
        return [e for e in self.mock_events if e.timestamp > cutoff]

# ======================= Agent 2: 去重与上下文 Agent =======================
class DedupAndContextAgent:
    """按实体 + 时间窗口聚合相关事件，去除重复，生成上下文包"""
    
    def __init__(self, window_minutes: int = 5):
        self.window_minutes = window_minutes
    
    def group_events(self, events: List[Event]) -> List[List[Event]]:
        """将事件按实体分组，再按滑动窗口二次分组"""
        by_entity: Dict[str, List[Event]] = defaultdict(list)
        for e in events:
            by_entity[e.entity].append(e)
        
        final_groups = []
        for entity, evts in by_entity.items():
            evts_sorted = sorted(evts, key=lambda x: x.timestamp)
            current_window = []
            window_start = evts_sorted[0].timestamp if evts_sorted else None
            
            for ev in evts_sorted:
                if not current_window:
                    current_window.append(ev)
                    window_start = ev.timestamp
                else:
                    delta = (ev.timestamp - window_start).total_seconds() / 60
                    if delta <= self.window_minutes:
                        current_window.append(ev)
                    else:
                        final_groups.append(current_window)
                        current_window = [ev]
                        window_start = ev.timestamp
            if current_window:
                final_groups.append(current_window)
        return final_groups
    
    def deduplicate_group(self, group: List[Event]) -> List[Event]:
        """根据消息内容的相似哈希去除重复（简单模拟）"""
        seen = set()
        unique = []
        for e in group:
            key = hashlib.md5(f"{e.source}_{e.event_type}_{e.message[:50]}".encode()).hexdigest()
            if key not in seen:
                seen.add(key)
                unique.append(e)
        return unique
    
    def build_context(self, group: List[Event]) -> Dict[str, Any]:
        """为推理 Agent 构建结构化上下文"""
        events_summary = []
        for e in group:
            events_summary.append({
                "source": e.source,
                "type": e.event_type,
                "time": e.timestamp.strftime("%H:%M:%S"),
                "message": e.message,
                "severity": e.severity
            })
        return {
            "entity": group[0].entity if group else "unknown",
            "time_range": f"{min(e.timestamp for e in group)} -> {max(e.timestamp for e in group)}",
            "events": events_summary
        }

# ======================= Agent 3: 长链推理 Agent =======================
class ReasoningAgent:
    """使用 LLM 或多步规则进行根因推理"""
    
    def __init__(self):
        if USE_REAL_LLM and OPENAI_AVAILABLE and OPENAI_API_KEY != "your-api-key-here":
            openai.api_key = OPENAI_API_KEY
            self.llm_enabled = True
        else:
            self.llm_enabled = False
            print("[推理] 使用规则引擎（模拟推理）")
    
    def rule_based_inference(self, context: Dict) -> Tuple[str, float, str]:
        """内置规则推理（演示用）"""
        events = context["events"]
        # 规则1：变更后出现连接池耗尽 -> 配置问题
        has_change = any(e["type"] == "change" for e in events)
        has_pool_error = any("connection pool" in e["message"].lower() for e in events)
        if has_change and has_pool_error:
            return ("数据库连接池配置错误，新版本修改的连接池参数过小", 0.92, 
                    "检测到部署变更后立即出现 'connection pool exhausted' 错误")
        
        # 规则2：高延迟 + 错误日志 -> 资源瓶颈
        has_high_latency = any("延迟" in e["message"] or "duration" in e["message"] for e in events)
        has_500 = any("500" in e["message"] for e in events)
        if has_high_latency and has_500:
            return ("后端服务处理能力不足或下游依赖超时", 0.75, "延迟飙升伴随 500 错误，可能是线程池耗尽或数据库慢查询")
        
        return ("未明确根因，建议人工排查", 0.30, "事件模式不匹配已知规则")
    
    def llm_based_inference(self, context: Dict) -> Tuple[str, float, str]:
        """调用 OpenAI 进行长链推理"""
        if not self.llm_enabled:
            return self.rule_based_inference(context)
        
        prompt = f"""
你是一个 SRE 根因分析专家。根据以下监控事件序列，进行多步推理：
1. 按时间线重建事件顺序
2. 识别可能的因果链
3. 输出最可能的根因、置信度(0~1)以及推理依据

上下文：
{json.dumps(context, indent=2, default=str)}

请严格按以下格式输出：
根因：<一句话描述>
置信度：<数字>
依据：<推理过程>
"""
        try:
            response = openai.ChatCompletion.create(
                model=MODEL_NAME,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_tokens=300
            )
            text = response.choices[0].message.content
            # 简单解析
            root_cause = "LLM 推理结果"
            confidence = 0.7
            reasoning = text
            # 尝试提取
            for line in text.split('\n'):
                if line.startswith("根因："):
                    root_cause = line.replace("根因：", "").strip()
                elif line.startswith("置信度："):
                    try:
                        confidence = float(line.replace("置信度：", "").strip())
                    except:
                        pass
                elif line.startswith("依据："):
                    reasoning = line.replace("依据：", "").strip()
            return root_cause, confidence, reasoning
        except Exception as e:
            print(f"LLM 调用失败: {e}，降级到规则引擎")
            return self.rule_based_inference(context)
    
    def infer(self, context: Dict) -> Dict:
        entity = context["entity"]
        root_cause, confidence, reasoning = self.llm_based_inference(context)
        return {
            "entity": entity,
            "root_cause": root_cause,
            "confidence": confidence,
            "reasoning": reasoning,
            "context": context
        }

# ======================= Agent 4: 验证 Agent =======================
class VerificationAgent:
    """模拟在隔离环境验证根因假设"""
    
    def verify(self, inference_result: Dict) -> Tuple[bool, str]:
        """模拟验证操作（如连接池检查）"""
        root_cause = inference_result["root_cause"].lower()
        if "连接池" in root_cause or "pool" in root_cause:
            # 模拟验证：检查实际连接池配置
            simulated_current_pool_size = 5
            if simulated_current_pool_size < 20:
                return True, "验证成功：当前连接池大小为5，远小于建议值20，确认根因"
        if "延迟" in root_cause or "500" in root_cause:
            # 模拟验证失败
            return False, "验证未通过：手动测试发现数据库响应正常，怀疑是网络抖动"
        # 默认验证通过（保守）
        return True, "模拟验证通过（无自动化验证步骤）"

# ======================= Agent 5: 修复执行 Agent =======================
class RemediationAgent:
    """自动执行低风险修复或生成审批工单"""
    
    def __init__(self, ticket_system):
        self.ticket_sys = ticket_system
    
    def remediate(self, inference_result: Dict, verified: bool, verification_msg: str) -> Dict:
        confidence = inference_result["confidence"]
        root_cause = inference_result["root_cause"]
        
        # 高风险修复需要审批
        if "连接池" in root_cause and confidence > 0.85:
            # 自动修复（模拟执行）
            action = "自动修改连接池配置：将 max_connections 从 5 调整到 50"
            executed = True
            print(f"[修复] 自动执行: {action}")
            return {"status": "auto_fixed", "action": action, "ticket_id": None}
        
        elif "延迟" in root_cause:
            # 生成工单需人工确认
            description = f"根因: {root_cause}\n验证结果: {verification_msg}\n建议操作: 扩容 order-service 实例数或优化慢查询"
            ticket_id = self.ticket_sys.create_ticket(
                title=f"【需审批】{root_cause[:50]}",
                description=description,
                evidence=json.dumps(inference_result["context"], indent=2)
            )
            print(f"[修复] 生成审批工单 #{ticket_id}")
            return {"status": "ticket_created", "action": description, "ticket_id": ticket_id}
        else:
            # 低置信度，走人工排查
            ticket_id = self.ticket_sys.create_ticket(
                title="人工排查：未自动定位根因",
                description=f"推理结果：{root_cause}\n置信度{confidence}\n原始上下文见附件",
                evidence=json.dumps(inference_result["context"], indent=2)
            )
            print(f"[修复] 生成人工排查工单 #{ticket_id}")
            return {"status": "human_required", "action": "人工排查", "ticket_id": ticket_id}

# ======================= 主流程 =======================
def run_agent_pipeline():
    print("=== 跨系统智能工单根因分析 & 自动修复 Agent 启动 ===")
    
    # 初始化 Agent
    perception = PerceptionAgent()
    dedup_agent = DedupAndContextAgent(window_minutes=5)
    reasoning_agent = ReasoningAgent()
    verification_agent = VerificationAgent()
    ticket_sys = FakeTicketSystem()
    remediation_agent = RemediationAgent(ticket_sys)
    
    # 1. 获取原始事件
    events = perception.fetch_recent_events(since_minutes=30)
    print(f"感知到 {len(events)} 个原始事件")
    
    # 2. 分组与去重
    groups = dedup_agent.group_events(events)
    print(f"聚合为 {len(groups)} 个事件组")
    
    final_reports = []
    for group in groups:
        if not group:
            continue
        unique_group = dedup_agent.deduplicate_group(group)
        context = dedup_agent.build_context(unique_group)
        print(f"\n--- 处理实体: {context['entity']} ---")
        
        # 3. 长链推理
        inference = reasoning_agent.infer(context)
        print(f"推理根因: {inference['root_cause']} (置信度 {inference['confidence']})")
        
        # 4. 验证
        verified, verify_msg = verification_agent.verify(inference)
        print(f"验证结果: {'通过' if verified else '未通过'} - {verify_msg}")
        
        # 5. 修复
        remediation_result = remediation_agent.remediate(inference, verified, verify_msg)
        
        final_reports.append({
            "entity": context['entity'],
            "root_cause": inference['root_cause'],
            "confidence": inference['confidence'],
            "verification": verify_msg,
            "remediation": remediation_result
        })
    
    # 输出最终报告
    print("\n=== 最终报告 ===")
    print(json.dumps(final_reports, indent=2, default=str))
    
    # 打印所有工单
    print("\n=== 生成的工单 ===")
    for t in ticket_sys.tickets:
        print(f"工单 #{t['id']}: {t['title']} - {t['status']}")
    
    return final_reports

if __name__ == "__main__":
    run_agent_pipeline()