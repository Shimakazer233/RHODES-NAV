RHODES NAV · 欧卡 2 信号灯助手 —— 自定义语音包模板
====================================================

使用方式（三选一，全部本机离线处理，绝不上传）：
  1. 仅替换一条：在设置页点击「替换这一条」，选一条你自己的 WAV 或 MP3 即可生效。
  2. 文件夹导入：把录好的音频按下方文件名放入本目录，点击「导入语音包」选本目录。
  3. ZIP 导入：把本目录压缩成 .zip，点击「导入语音包」选该 ZIP 文件。

推荐文件名与中文参考台词（支持部分导入，缺失项按设置自动回退）：
  [核心停车与绿波 V2 动作短句（不报具体数字，旧包已有 greenwave_hold 自动复用）]
    ready.wav                -> 即将绿灯
    greenwave_hold.wav       -> 保持车速，可不停车过灯。（兼容旧录：请保持车速）
    greenwave_accelerate.wav -> 稍加速，可不停车过灯。
    greenwave_decelerate.wav -> 稍减速，可不停车过灯。

  [旧版数字录音（仅保留导入兼容，绿波 V2 不再播放数字语音）]
    greenwave_30.wav         -> 绿波建议时速三十公里
    greenwave_40.wav         -> 绿波建议时速四十公里
    greenwave_45.wav         -> 绿波建议时速四十五公里
    greenwave_50.wav         -> 绿波建议时速五十公里

  [高速出口与高速分流提前提示（左右独立镜像，支持连续第二个出口与主路直行确认）]
    toll_ahead.wav                       -> 前方收费站，请注意减速。
    highway_exit_right.wav               -> 前方即将驶离高速，请提前向右侧车道靠拢
    highway_exit_left.wav                -> 前方即将驶离高速，请提前向左侧车道靠拢
    highway_exit_second_right.wav        -> 前方第二个出口驶离高速，请提前向右侧车道靠拢
    highway_exit_second_left.wav         -> 前方第二个出口驶离高速，请提前向左侧车道靠拢
    highway_split_right.wav              -> 前方高速分流，请靠右侧车道行驶
    highway_split_left.wav               -> 前方高速分流，请靠左侧车道行驶
    highway_split_second_right.wav       -> 前方第二个路口高速分流，请靠右侧车道行驶
    highway_split_second_left.wav        -> 前方第二个路口高速分流，请靠左侧车道行驶
    highway_straight.wav                 -> 请沿主路继续直行
    highway_keep_left.wav                -> 前方靠左，沿主路继续行驶
    highway_keep_right.wav               -> 前方靠右，沿主路继续行驶
    highway_straight_then_exit_right.wav -> 前方沿主路直行，随后从右侧出口驶离高速
    highway_straight_then_exit_left.wav  -> 前方沿主路直行，随后从左侧出口驶离高速
    highway_straight_then_split_right.wav-> 前方沿主路直行，随后右侧高速分流
    highway_straight_then_split_left.wav -> 前方沿主路直行，随后左侧高速分流

  [限速辅助提前预告整句（12 档优先独立整句，不念距离/原限速/单位）]
    speed_limit_ahead_10.wav   -> 前方限速十。
    speed_limit_ahead_20.wav   -> 前方限速二十。
    speed_limit_ahead_30.wav   -> 前方限速三十。
    speed_limit_ahead_40.wav   -> 前方限速四十。
    speed_limit_ahead_50.wav   -> 前方限速五十。
    speed_limit_ahead_60.wav   -> 前方限速六十。
    speed_limit_ahead_70.wav   -> 前方限速七十。
    speed_limit_ahead_80.wav   -> 前方限速八十。
    speed_limit_ahead_90.wav   -> 前方限速九十。
    speed_limit_ahead_100.wav  -> 前方限速一百。
    speed_limit_ahead_110.wav  -> 前方限速一百一十。
    speed_limit_ahead_120.wav  -> 前方限速一百二十。

  [数字片段拼接（支持绿波 1~99 及限速 1~199 自动普通话拼接，如 35=三十五、130=一百三十）]
    parts/prefix.wav              -> 绿波建议时速
    parts/ahead_speed_limit.wav   -> 前方限速
    parts/current_speed_limit.wav -> 当前限速
    parts/0.wav ~ parts/9.wav     -> 零、一、二、三、四、五、六、七、八、九
    parts/10.wav                  -> 十
    parts/100.wav                 -> 百
    parts/suffix.wav              -> 公里

注意：
  - 支持 WAV / MP3，导入时会自动转为 22050Hz 单声道 16-bit PCM 并统一响度、保留首尾余量。
  - 删除自定义语音包时只删除助手副本，绝不会删除你电脑上的原始录音文件。