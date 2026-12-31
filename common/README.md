# common（L0 跨域稳定基础）

只允许真正跨域且稳定的基础契约与纯工具，不承载业务状态、策略规则、节点/边模型或存储访问。
禁止 import 任何 M1–M6 模块或 `composition`；组件与测试命令以根 [components.json](../components.json) 为唯一声明。
