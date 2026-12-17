## #862 插话延迟（秒）

| 场景 | 插话 | A 状态 | 到达→入邮箱 | 到达→执行权 | 到达→看到它的请求 | 该请求模型时间 | 到达→首条交付 | 由谁的请求看到 | A、B 之外的模型请求 | 各 Work 模型请求 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| group/bare | aside:今天开会吗 | long_request | 0.042 | None | 1.361 | 0.05 | 1.44 | A | 1 | {'A': 4, '处理尚未答复的直接请求 event:3': 1} |
| group/reply_to | aside:今天开会吗 | long_request | 0.017 | None | 1.346 | 0.05 | 1.426 | A | 0 | {'A': 4} |
| private/bare | aside:今天开会吗 | long_request | 0.027 | None | 1.387 | 0.05 | 1.477 | A | 1 | {'A': 4, '处理尚未答复的直接请求 event:3': 1} |
| private/reply_to | aside:今天开会吗 | long_request | 0.017 | None | 1.366 | 0.05 | 1.461 | A | 0 | {'A': 4} |
| group/bare | b_result:B 结果 | long_request | None | 1.441 | 1.565 | 0.05 | 1.644 | B | 0 | {'A': 3, 'B': 3} |
| private/bare | b_result:B 结果 | long_request | None | 1.424 | 1.471 | 0.05 | 1.558 | B | 0 | {'A': 3, 'B': 3} |
| group/bare | correction:A 改用 Documents-RED 目录 | long_request | 0.016 | None | 1.345 | 0.05 | 1.458 | A | 0 | {'A': 4} |
| private/bare | correction:A 改用 Documents-RED 目录 | long_request | 0.019 | None | 1.35 | 0.05 | 1.45 | A | 0 | {'A': 4} |
| group/bare | other_conversation:今天开会吗 | long_request | None | 0.037 | 0.055 | 0.05 | 0.122 | new_turn | 0 | {'A': 3} |
| private/bare | other_conversation:今天开会吗 | long_request | None | 0.056 | 0.071 | 0.05 | 0.133 | new_turn | 0 | {'A': 3} |
| group/bare | aside:今天开会吗 | parked | None | 0.032 | 0.048 | 0.05 | 0.11 | new_turn | 0 | {'A': 2} |
| group/reply_to | aside:今天开会吗 | parked | None | 0.029 | 0.045 | 0.05 | 0.108 | new_turn | 0 | {'A': 2} |
| private/bare | aside:今天开会吗 | parked | None | 0.027 | 0.045 | 0.05 | 0.113 | new_turn | 0 | {'A': 2} |
| private/reply_to | aside:今天开会吗 | parked | None | 0.031 | 0.046 | 0.05 | 0.118 | new_turn | 0 | {'A': 2} |
| group/bare | b_result:B 结果 | parked | None | 0.02 | 0.066 | 0.05 | 0.144 | B | 0 | {'A': 2, 'B': 3} |
| private/bare | b_result:B 结果 | parked | None | 0.027 | 0.07 | 0.05 | 0.155 | B | 0 | {'A': 2, 'B': 3} |
| group/bare | correction:A 改用 Documents-RED 目录 | parked | None | 0.032 | 0.047 | 0.05 | 0.109 | new_turn | 0 | {'A': 2} |
| private/bare | correction:A 改用 Documents-RED 目录 | parked | None | 0.027 | 0.044 | 0.05 | 0.111 | new_turn | 0 | {'A': 2} |
| group/bare | other_conversation:今天开会吗 | parked | None | 0.032 | 0.049 | 0.05 | 0.116 | new_turn | 0 | {'A': 2} |
| private/bare | other_conversation:今天开会吗 | parked | None | 0.039 | 0.053 | 0.05 | 0.115 | new_turn | 0 | {'A': 2} |
| group/bare | aside:今天开会吗 | short_tools | 0.019 | None | 0.218 | 0.05 | 0.299 | A | 1 | {'A': 11, '处理尚未答复的直接请求 event:3': 1} |
| group/reply_to | aside:今天开会吗 | short_tools | 0.019 | None | 0.269 | 0.05 | 0.349 | A | 0 | {'A': 11} |
| private/bare | aside:今天开会吗 | short_tools | 0.026 | None | 0.182 | 0.05 | 0.271 | A | 1 | {'A': 11, '处理尚未答复的直接请求 event:3': 1} |
| private/reply_to | aside:今天开会吗 | short_tools | 0.015 | None | 0.173 | 0.05 | 0.264 | A | 0 | {'A': 11} |
| group/bare | b_result:B 结果 | short_tools | None | 1.58 | 1.631 | 0.05 | 1.709 | B | 0 | {'A': 10, 'B': 3} |
| private/bare | b_result:B 结果 | short_tools | None | 1.437 | 1.486 | 0.05 | 1.569 | B | 0 | {'A': 10, 'B': 3} |
| group/bare | correction:A 改用 Documents-RED 目录 | short_tools | 0.017 | None | 0.168 | 0.05 | 0.257 | A | 0 | {'A': 11} |
| private/bare | correction:A 改用 Documents-RED 目录 | short_tools | 0.016 | None | 0.172 | 0.05 | 0.273 | A | 0 | {'A': 11} |
| group/bare | flood:今天开会吗0 | short_tools | 0.019 | None | 0.175 | 0.05 | 0.359 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| group/bare | flood:今天开会吗1 | short_tools | 0.018 | None | 0.087 | 0.05 | 0.24 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| group/bare | flood:今天开会吗2 | short_tools | 0.033 | None | 0.102 | 0.05 | 0.179 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| group/bare | flood:今天开会吗3 | short_tools | 0.016 | None | 0.253 | 0.05 | 0.33 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| group/bare | flood:今天开会吗4 | short_tools | 0.026 | None | 0.077 | 0.05 | 0.184 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| group/reply_to | flood:今天开会吗0 | short_tools | 0.016 | None | 0.201 | 0.05 | 0.386 | A | 0 | {'A': 14} |
| group/reply_to | flood:今天开会吗1 | short_tools | 0.026 | None | 0.118 | 0.05 | 0.331 | A | 0 | {'A': 14} |
| group/reply_to | flood:今天开会吗2 | short_tools | 0.024 | None | 0.068 | 0.05 | 0.166 | A | 0 | {'A': 14} |
| group/reply_to | flood:今天开会吗3 | short_tools | 0.016 | None | 0.249 | 0.05 | 0.328 | A | 0 | {'A': 14} |
| group/reply_to | flood:今天开会吗4 | short_tools | 0.021 | None | 0.072 | 0.05 | 0.172 | A | 0 | {'A': 14} |
| private/bare | flood:今天开会吗0 | short_tools | 0.016 | None | 0.161 | 0.05 | 0.341 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| private/bare | flood:今天开会吗1 | short_tools | 0.013 | None | 0.073 | 0.05 | 0.205 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| private/bare | flood:今天开会吗2 | short_tools | 0.023 | None | 0.075 | 0.05 | 0.158 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| private/bare | flood:今天开会吗3 | short_tools | 0.014 | None | 0.239 | 0.05 | 0.324 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| private/bare | flood:今天开会吗4 | short_tools | 0.017 | None | 0.065 | 0.05 | 0.179 | A | 5 | {'A': 14, '处理尚未答复的直接请求 event:10': 1, '处理尚未答复的直接请求 event:3': 1, '处理尚未答复的直接请求 event:4': 1, '处理尚未答复的直接请求 event:6': 1, '处理尚未答复的直接请求 event:9': 1} |
| private/reply_to | flood:今天开会吗0 | short_tools | 0.018 | None | 0.159 | 0.05 | 0.34 | A | 0 | {'A': 14} |
| private/reply_to | flood:今天开会吗1 | short_tools | 0.014 | None | 0.073 | 0.05 | 0.203 | A | 0 | {'A': 14} |
| private/reply_to | flood:今天开会吗2 | short_tools | 0.029 | None | 0.072 | 0.05 | 0.162 | A | 0 | {'A': 14} |
| private/reply_to | flood:今天开会吗3 | short_tools | 0.017 | None | 0.246 | 0.05 | 0.329 | A | 0 | {'A': 14} |
| private/reply_to | flood:今天开会吗4 | short_tools | 0.014 | None | 0.07 | 0.05 | 0.187 | A | 0 | {'A': 14} |
| group/bare | other_conversation:今天开会吗 | short_tools | None | 0.043 | 0.066 | 0.05 | 0.133 | new_turn | 0 | {'A': 10} |
| private/bare | other_conversation:今天开会吗 | short_tools | None | 0.041 | 0.055 | 0.05 | 0.119 | new_turn | 0 | {'A': 10} |

## #891 设备 CI 监看

| 来源 | 场景 | 首个结果 | 用时 s | 首个结果含 git 报错 | 交付 tick | 唤醒原因 | git 错误 | API 查询 | exec 次数 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 基线 e9220328 | loop_home | running | 0.01 | False | [] | None | None | None | None |
| 基线 e9220328 | watch_home | running | 0.01 | False | [] | None | None | None | None |
| 基线 e9220328 | watch_missing | running | 0.06 | False | ['next_tick'] | signal | 0 | 1 | 1 |
| 基线 e9220328 | watch_repo_fail | running | 0.01 | False | ['next_tick'] | signal | 0 | 1 | 1 |
| 基线 e9220328 | watch_repo_pass | running | 0.01 | False | ['next_tick'] | signal | 0 | 1 | 1 |
| 基线 e9220328 | watch_source_error | running | 0.01 | False | ['next_tick'] | signal | 0 | 1 | 1 |
| 本分支 | loop_home | running | 4.52 | True | ['deadline'] | deadline | 6 | 0 | 1 |
| 本分支 | watch_home | failed | 0.68 | True | [] | None | 1 | 0 | 1 |
| 本分支 | watch_missing | failed | 0.23 | False | [] | None | 0 | 1 | 1 |
| 本分支 | watch_repo_fail | running | 4.52 | False | ['next_tick'] | signal | 0 | 22 | 1 |
| 本分支 | watch_repo_pass | running | 4.52 | False | ['next_tick'] | signal | 0 | 23 | 1 |
| 本分支 | watch_source_error | running | 4.52 | False | ['next_tick'] | signal | 0 | 23 | 1 |
