const JobsDesk = {
  props: ['items'],
  emits: ['record-weight'],
  template: `
    <div class="rc-card">
      <h2>浇注工单</h2>
      <table class="rc-table">
        <thead><tr>
          <th>工单号</th><th>模具</th><th>型腔</th><th>配方</th><th>状态</th>
          <th>工单合模标记</th><th>合模传感器</th><th>正式重量</th><th>操作</th>
        </tr></thead>
        <tbody>
          <tr v-for="j in items" :key="j.id" :class="{ 'rc-row-seam': j.clamp_sensor_ok === 0 }">
            <td>{{ j.job_code }}</td>
            <td>{{ j.mold_code }}</td>
            <td>{{ j.cavity_name || '—' }}</td>
            <td>{{ j.recipe_code }}</td>
            <td>{{ j.status }}</td>
            <td>{{ j.clamp_ok ? '已到位' : '未合模' }}</td>
            <td>
              <span :class="j.clamp_sensor_ok === 0 ? 'rc-badge rc-badge-bad' : 'rc-badge rc-badge-ok'">
                {{ j.clamp_sensor_ok === 0 ? '未到位·有缝' : '到位' }}
              </span>
            </td>
            <td>{{ j.pour_weight_g > 0 ? j.pour_weight_g + ' g' : '—（未记）' }}</td>
            <td>
              <button v-if="j.status === '在浇注'" class="rc-btn-ghost rc-btn-sm"
                @click="$emit('record-weight', j)">记重量</button>
              <span v-else>—</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p class="rc-hint">
        合模传感器取模具实时信号：分型面能伸进一张纸、合模销未到底时，
        称重写口按口径甲整笔退回——正式重量栏保持空白、浇注数不加一、料桶余量不减。
        须知里的“合模复位口诀”只是提醒，不能把未到位写成已到位。
      </p>
    </div>
  `,
};
