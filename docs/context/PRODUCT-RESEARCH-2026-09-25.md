# 语义摄像头：产品研究资料库（首批）

更新：2026-09-25。此文件是供产品决策使用的资料索引，不等于项目已实现或已验证。只记录来源可核实的能力、可借鉴之处和下一步验证问题。以后按日期追加资料与实验结果，保留来源和发现时间。

## 一、产品问题与边界

目标：固定机位长期守候。首次使用建立完整场所基线；快系统持续、低成本地发现和保存事件事实并及时提醒；慢系统在事件进行中和结束后按预算增加语义理解；数月后的环境差异和变化规律可以追溯。静止画面不反复调用理解模型，但摄像头、轻量观察和低频复核仍需运行。规则表达特别关注与通知偏好，不定义事件是否存在。

当前必须区分六类证据：设计稿、模块代码、单测、默认入口闭环、真实摄像头端到端、真实质量测量。研究材料不能替代后两类。

## 二、竞品与互操作：看其真实能力，不照搬分类

| 来源 | 已核实内容 | 对本项目的用途 / 仍需验证 |
|---|---|---|
| [Frigate Review](https://docs.frigate.video/configuration/review/) | 一个 review item 覆盖同一相机一段活动，可含多个被跟踪对象；区分 alert 和 detection。 | 借鉴“一个过程、多对象、一个时间段”的呈现。我们的事件仍应允许无对象类别命中的画面变化，需用真实视频验证。 |
| [Frigate MQTT](https://docs.frigate.video/integrations/mqtt/) | review 项有 new、update、end 生命周期，开始后可随新对象或级别变化更新。 | 初始事实提醒与后续语义补充可共享稳定事件 ID；验证通知重复和版本顺序。 |
| [Frigate Object Descriptions](https://docs.frigate.video/configuration/genai/genai_objects/) | 描述通常在目标生命周期结束时生成，也可在显著变化若干帧后提前生成。 | 提前理解的触发应基于信息增量和预算，测首次提醒、语义更新各自时延。 |
| [Frigate Semantic Search](https://docs.frigate.video/configuration/semantic_search/) | 以目标缩略图和描述做嵌入检索；文档警示文字到图像阈值触发不稳定。 | 检索相似性不应直接写成事实判断；模式复用需有证据门槛与可撤销更新。 |
| [Frigate Stationary Objects](https://docs.frigate.video/configuration/stationary_objects/) | 目标静止后降低重复检测，但有复核频率设置。 | 静止省算力必须保留定期复核，测试静止的人、新出现后不动的物体。 |
| [Axis Event and Action Services](https://developer.axis.com/vapix/network-video/event-and-action-services/) | 厂商事件包含移动、昼夜模式、遮挡/转向/失焦等相机篡改信号。 | 把视角变化、遮挡、成像模态切换作为基线失效/重新校准信号，不能统称环境变迁。 |
| [ONVIF Profile T](https://www.onvif.org/profiles/profile-t/) | IP 视频、元数据、运动/篡改事件的互操作范围。 | 实机接入测试要记录摄像头宣称与实际支持的 Profile、事件与时间戳；不假定所有设备都给完整元数据。 |

## 三、固定机位环境记忆：首识别、版本与跨月比较

| 来源 | 资料价值 | 应落到的实验 |
|---|---|---|
| [CDnet 2014 官方数据集](http://jacarini.dinf.usherbrooke.ca/dataset2014/) 与 [原论文](https://openaccess.thecvf.com/content_cvpr_workshops_2014/W12/papers/Wang_CDnet_2014_An_2014_CVPR_paper.pdf) | 变化检测基准覆盖多类困难背景，包括动态背景、阴影、夜间、间歇性目标、相机抖动等。 | 首次基线与帧差门控必须分场景报告漏检、误报；不能用一组阈值证明所有季节、昼夜可靠。 |
| [OpenCV 背景减除教程](https://docs.opencv.org/4.x/d1/dc5/tutorial_background_subtraction.html) | 静态相机的前景掩膜依赖随时间更新的背景模型。 | 把即时背景模型与长期、可版本化的“场所语义基线”分开保存；否则背景自适应可能吞掉永久变化。此为本项目设计推论。 |
| [Street Scene 数据集](https://www.merl.com/research/downloads/StreetScene) | 固定相机、跨不同时间拍摄的视频异常基准，官方页说明采集跨两个夏季。 | 用于检验固定视角下的异常事件；不等于四季或月级环境变迁验证。 |
| [STVchrono 原论文](https://openaccess.thecvf.com/content/CVPR2024/papers/Sun_The_STVchrono_Dataset_Towards_Continuous_Change_Recognition_in_Time_CVPR_2024_paper.pdf) | 长时段场景变化定位和描述的研究资料。 | 可借鉴“变化发生的时间、位置、描述”三元表示；其街景图片域与固定监控画面不同，不能直接当产品质量证据。 |
| [Axis 相机篡改事件](https://developer.axis.com/vapix/network-video/event-and-action-services/) | 转向、遮盖、失焦可有明确设备事件。 | 建立“场所真的改变”与“相机自己改变”的分流测试。 |

**拟定产品合同（待实验确认）**：首次识别生成 `baseline_id`、相机姿态/成像模态、全景证据、区域对象和不确定项；长期变化产生独立的 `change_id`，引用前后基线和中间证据；当相机移动或夜视切换时先标记可比性，再给出变化判断。跨月比较要保留历史基线，不能只覆盖当前环境概要。

## 四、事件发现与语义：测试集不是产品定义

| 来源 | 内容与适用边界 | 本项目用途 |
|---|---|---|
| [UCF-Crime 项目页](https://www.crcv.ucf.edu/projects/real-world/) | 真实监控异常检测研究，以视频级弱标签训练；异常类别只是研究任务设定。 | 测异常召回的一个素材来源；不把“异常”等同所有事件，也不以类别表定义产品事件。 |
| [UBnormal 原论文](https://openaccess.thecvf.com/content/CVPR2022/html/Acsintoae_UBnormal_New_Benchmark_for_Supervised_Open-Set_Video_Anomaly_Detection_CVPR_2022_paper.html) | 开放集异常检测基准，强调训练未见异常。 | 测系统面对未知活动时能否先保存事实与证据，而非必须命中规则/类别。合成与真实画面需分别报。 |
| [Street Scene](https://www.merl.com/research/downloads/StreetScene) | 固定机位街景异常。 | 按事件起止、定位、误报验证快系统；不拿帧级指标替代通知到达率。 |
| [Rethinking Metrics and Benchmarks of Video Anomaly Detection](https://arxiv.org/html/2505.19022) | 讨论帧级 AUC/AP 对事件时间定位的不足。 | 借鉴事件级评价，同时自定用户可感知的及时性与证据完整度。论文观点仍需结合项目样本验证。 |

**事件工作定义（产品草案）**：一个相机在时间上连续、可用证据说明的场所变化或活动过程；可先以“有人出现/物体移入/画面被遮挡”等可核实事实建立事件，不等待对意图的解释。事件 ID 贯穿观察、初始提醒、更新、闭合及归档。光照和雨雪等全局变化可能是环境状态事件，不能机械地当作入侵；需清楚标注判断依据。

## 五、验收资料清单：下一批资料与实测的优先顺序

1. **真实用户旅程**：一台固定摄像头首用识别、日常提醒、事后找事件、数月后看场所变化；采访家庭与小型场所用户，记录“有价值的提醒”和不可接受的漏报/骚扰频率。
2. **受控真实视频库**：同机位昼夜、雨雪、IR-CUT、断流恢复、遮挡、镜头移位、静止目标、慢速目标、长期摆设/施工变化；每段标起止、变化位置、可确定事实与无法确定部分。公开数据集只是补充。
3. **时延链路**：采集源时间戳 → 首个可信变化 → 事件落库 → 初始提醒发出/送达 → 语义更新；分别报告 P50/P95/P99、漏报和重复通知。不要以模块耗时代替用户收到提醒。
4. **预算链路**：静止时每小时理解模型调用/token、轻量观察 CPU、复核调用；重复事件的模式命中准确率与误复用率；基线比较的存储成本。
5. **长期记忆**：一周、一个月、数月的前后基线版本和中间证据；昼夜与季节变化是否被误说成结构变化；相机改位后是否停止错误比较。
6. **设备兼容**：摄像头实际 RTSP/ONVIF 能力、时间同步、断流恢复、码流选择和夜视切换；Linux 与 Win11 版分别留宿主机证据。
7. **资料授权**：逐一核对数据集条款、是否允许再分发/商用及个人画面授权；未核实前仅保存链接，不入公开仓库或训练包。

## 六、研究结论与待决策

- **优先级 1**：用无规则真实画面证明“发现 → 有证据的事件 → 及时事实提醒”成立；否则语义与规则功能都不能代表核心目标。
- **优先级 2**：把首次完整场景认识变成可版本化的长期环境记忆，明确场所变化与照明、天气、相机变化的分流。
- **优先级 3**：事件进行中做预算受控的语义增量更新，关闭后归档模式；测算 token 与误复用，而非只声明省算力。
- **未验证**：公开资料无法证明本项目当前实现达到上述指标；需按两个产品版的实机入口和真实视频分别验收。
