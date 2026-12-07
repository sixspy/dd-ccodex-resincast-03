const { createApp } = Vue;

createApp({
  components: {
    LoginGate, MetricDashboard, JobsDesk, CureDesk, InventoryDesk, QaDesk, HandbookPanel,
  },
  data() {
    return {
      user: null,
      tab: 'dash',
      tiles: {},
      busyBays: 0,
      lowPails: 0,
      jobs: [],
      bays: [],
      pails: [],
      samples: [],
      handbook: [],
      molds: [],
      flash: '',
      flashErr: false,
      modal: null,
      pourForm: { job_id: 1, vacuum_kpa: 90, clamp_ok: true },
      claimForm: { job_id: 1, mold_id: 1, lane: 'A' },
      weightForm: { job_id: null, job_code: '', grams: '', return_g: '' },
    };
  },
  computed: {
    pourJob() {
      const id = Number(this.pourForm.job_id);
      return this.jobs.find((j) => j.id === id) || null;
    },
    weightJob() {
      return this.jobs.find((j) => j.id === Number(this.weightForm.job_id)) || null;
    },
  },
  async mounted() {
    if (RcApi.token) {
      try {
        const me = await RcApi.json('/api/me');
        this.user = me.user;
        await this.refresh();
      } catch (_) {
        RcApi.setToken('');
      }
    }
  },
  methods: {
    onLogin(u) { this.user = u; this.refresh(); },
    logout() { RcApi.setToken(''); this.user = null; },
    async refresh() {
      this.flash = '';
      const m = await RcApi.metrics();
      this.tiles = m.tiles;
      this.busyBays = m.busy_bays;
      this.lowPails = m.low_pails;
      const j = await RcApi.jobs();
      this.jobs = j.items;
      const b = await RcApi.bays();
      this.bays = b.items;
      const p = await RcApi.pails();
      this.pails = p.items;
      const s = await RcApi.samples();
      this.samples = s.items;
      const h = await RcApi.handbook();
      this.handbook = h.sections;
      const molds = await RcApi.molds();
      this.molds = molds.items;
    },
    openPour() { this.modal = 'pour'; },
    openClaim() { this.modal = 'claim'; },
    closeModal() { this.modal = null; },
    async submitPour() {
      try {
        await RcApi.pour(this.pourForm);
        this.flash = '浇注动作已提交';
        this.flashErr = false;
        this.closeModal();
        await this.refresh();
      } catch (e) {
        this.flash = e.message;
        this.flashErr = true;
      }
    },
    async submitClaim() {
      try {
        await RcApi.claimMold(this.claimForm);
        this.flash = '占模成功';
        this.flashErr = false;
        this.closeModal();
        await this.refresh();
      } catch (e) {
        this.flash = e.message;
        this.flashErr = true;
      }
    },
    openWeight(job) {
      this.weightForm = {
        job_id: job.id,
        job_code: job.job_code,
        grams: job.pour_weight_g > 0 ? String(job.pour_weight_g) : '',
        return_g: '',
      };
      this.modal = 'weight';
    },
    async submitWeight() {
      const grams = Number(this.weightForm.grams);
      if (!grams || grams <= 0) {
        this.flash = '浇注重量须为正数克数';
        this.flashErr = true;
        return;
      }
      const returnG = this.weightForm.return_g === '' || this.weightForm.return_g == null
        ? null
        : Number(this.weightForm.return_g);
      try {
        await RcApi.pourWeight({
          job_id: this.weightForm.job_id,
          pour_weight_g: grams,
          return_weight_g: returnG,
        });
        this.flash = `重量 ${grams} g 已在合模到位核验通过后正式入账`;
        this.flashErr = false;
        this.closeModal();
        await this.refresh();
      } catch (e) {
        // 合模未到位时后端按口径甲整笔退回，错误信息直接上屏。
        this.flash = e.message;
        this.flashErr = true;
      }
    },
  },
  template: `
    <div class="rc-shell">
      <login-gate v-if="!user" @ok="onLogin" />
      <template v-else>
        <header class="rc-topbar">
          <div class="rc-brand">树脂冷铸 · {{ user.display_name }}</div>
          <nav class="rc-nav">
            <button :class="{active: tab==='dash'}" @click="tab='dash'">指标台</button>
            <button :class="{active: tab==='jobs'}" @click="tab='jobs'">工单</button>
            <button :class="{active: tab==='cure'}" @click="tab='cure'">固化</button>
            <button :class="{active: tab==='inv'}" @click="tab='inv'">料桶</button>
            <button :class="{active: tab==='qa'}" @click="tab='qa'">硬度</button>
            <button :class="{active: tab==='book'}" @click="tab='book'">须知</button>
            <button class="rc-btn-ghost" @click="logout">退出</button>
          </nav>
        </header>
        <div v-if="flash" :class="['rc-flash', flashErr ? 'err' : 'ok']">{{ flash }}</div>
        <metric-dashboard v-show="tab==='dash'" :tiles="tiles" :busy-bays="busyBays" :low-pails="lowPails"
          @open-pour="openPour" @open-claim="openClaim" />
        <jobs-desk v-show="tab==='jobs'" :items="jobs" @record-weight="openWeight" />
        <cure-desk v-show="tab==='cure'" :items="bays" />
        <inventory-desk v-show="tab==='inv'" :items="pails" />
        <qa-desk v-show="tab==='qa'" :items="samples" />
        <handbook-panel v-show="tab==='book'" :sections="handbook" />
        <div v-if="modal==='pour'" class="rc-modal-backdrop" @click.self="closeModal">
          <div class="rc-modal">
            <h2>开浇注</h2>
            <div class="rc-field"><label>工单ID</label><input type="number" v-model.number="pourForm.job_id" /></div>
            <div class="rc-field"><label>真空 kPa</label><input type="number" v-model.number="pourForm.vacuum_kpa" /></div>
            <div class="rc-field"><label>现场合模确认（以模具传感器为准）</label><input type="checkbox" v-model="pourForm.clamp_ok" /></div>
            <div v-if="pourJob" :class="pourJob.clamp_sensor_ok === 0 ? 'rc-clamp-warn' : 'rc-hint'">
              模具 {{ pourJob.mold_code }}（{{ pourJob.cavity_name || '型腔' }}）合模传感器：
              <b>{{ pourJob.clamp_sensor_ok === 0 ? '未到位·分型面有缝，禁开浇注/禁记重量' : '到位' }}</b>。
              勾选只是现场确认，复位口诀不能把销未到底写成已到位。
            </div>
            <button class="rc-btn-primary" @click="submitPour">确认浇注</button>
            <button class="rc-btn-ghost" @click="closeModal">取消</button>
          </div>
        </div>
        <div v-if="modal==='weight'" class="rc-modal-backdrop" @click.self="closeModal">
          <div class="rc-modal">
            <h2>记浇注重量</h2>
            <div class="rc-field"><label>工单</label><input :value="weightForm.job_code || weightForm.job_id" disabled /></div>
            <div v-if="weightJob && weightJob.clamp_sensor_ok === 0" class="rc-clamp-warn">
              模具 {{ weightJob.mold_code }} 合模传感器未到位（合模销未到底、分型面有缝）。
              提交后写口将整笔退回：正式重量栏不留数、料桶不扣减、不得进固化房。
            </div>
            <div class="rc-field"><label>地磅克数（g）</label><input type="number" step="0.1" v-model.number="weightForm.grams" /></div>
            <div class="rc-field"><label>余料回称（g，可空）</label><input type="number" step="0.1" v-model.number="weightForm.return_g" /></div>
            <button class="rc-btn-primary" @click="submitWeight">提交称重写口</button>
            <button class="rc-btn-ghost" @click="closeModal">取消</button>
          </div>
        </div>
        <div v-if="modal==='claim'" class="rc-modal-backdrop" @click.self="closeModal">
          <div class="rc-modal">
            <h2>占模具</h2>
            <div class="rc-field"><label>工单ID</label><input type="number" v-model.number="claimForm.job_id" /></div>
            <div class="rc-field"><label>模具ID</label><input type="number" v-model.number="claimForm.mold_id" /></div>
            <div class="rc-field"><label>车道</label><input v-model="claimForm.lane" /></div>
            <button class="rc-btn-primary" @click="submitClaim">确认占用</button>
            <button class="rc-btn-ghost" @click="closeModal">取消</button>
          </div>
        </div>
      </template>
    </div>
  `,
}).mount('#app');
