const CureDesk = {
  props: ['items'],
  template: `
    <div class="rc-card"><h2>固化房位</h2>
      <table class="rc-table"><thead><tr><th>房位</th><th>区域</th><th>探头</th><th>状态</th><th>预约工单</th></tr></thead>
      <tbody><tr v-for="b in items" :key="b.id">
        <td>{{ b.bay_code }}</td><td>{{ b.zone }}</td>
        <td>{{ b.probe_ok ? '正常' : '断线' }}</td>
        <td>{{ b.status }}</td>
        <td>{{ b.job_code || '—' }}</td>
      </tr></tbody></table>
      <p class="rc-hint">房位预约与工单进入“固化中”在同一数据库事务内落账：指标台固化块跳变时，本页必须同时出现对应预约工单；带缝未合模的叶轮不得入房。</p>
    </div>`
};
