document.addEventListener('alpine:init', () => {
  Alpine.data('compressForm', () => ({
    file: null,
    previewUrl: '',
    quality: 80,
    maxWidth: '',
    maxHeight: '',
    format: 'original',
    resizeMode: 'fit',
    autoRotate: true,
    grayscale: false,
    sharpen: false,
    keepMetadata: false,
    busy: false,
    error: '',
    jobId: '',
    status: '',
    statusClass: 'tag',
    resultUrl: '',
    downloadUrl: '',
    beforeUrl: '',
    beforeBytes: 0,
    afterBytes: 0,
    savedBytes: 0,
    savingsPercent: 0,
    statusUrlTemplate: '',
    maxUploadBytes: 0,
    pollTimer: null,

    init() {
      this.statusUrlTemplate = this.$el.dataset.statusUrl || '';
      this.maxUploadBytes = parseInt(this.$el.dataset.maxUploadBytes || '0', 10);
    },

    pickFile(event) {
      this.setFile(event.target.files && event.target.files[0]);
    },

    dropFile(event) {
      this.setFile(event.dataTransfer.files && event.dataTransfer.files[0]);
    },

    setFile(file) {
      this.error = '';
      if (!file) {
        this.file = null;
        this.previewUrl = '';
        return;
      }
      if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
        this.error = 'Only JPEG, PNG and WEBP images are accepted.';
        this.file = null;
        this.previewUrl = '';
        return;
      }
      if (this.maxUploadBytes && file.size > this.maxUploadBytes) {
        this.error = 'Image exceeds the 10 MB limit.';
        this.file = null;
        this.previewUrl = '';
        return;
      }
      this.file = file;
      const reader = new FileReader();
      reader.onload = () => {
        this.previewUrl = reader.result;
      };
      reader.readAsDataURL(file);
    },

    async submit(event) {
      if (!this.file) {
        this.error = 'Choose an image to compress.';
        return;
      }
      this.busy = true;
      this.error = '';
      this.jobId = '';
      this.status = '';
      this.resultUrl = '';
      this.downloadUrl = '';
      this.beforeUrl = '';
      this.beforeBytes = 0;
      this.afterBytes = 0;
      this.savedBytes = 0;
      this.savingsPercent = 0;

      const form = event.target;
      const data = new FormData();
      data.append('csrf_token', form.querySelector('input[name="csrf_token"]').value);
      data.append('file', this.file);
      data.append('quality', this.quality);
      if (this.maxWidth) data.append('max_width', this.maxWidth);
      if (this.maxHeight) data.append('max_height', this.maxHeight);
      data.append('output_format', this.format);
      data.append('resize_mode', this.resizeMode);
      data.append('auto_rotate', this.autoRotate ? '1' : '0');
      data.append('grayscale', this.grayscale ? '1' : '0');
      data.append('sharpen', this.sharpen ? '1' : '0');
      data.append('keep_metadata', this.keepMetadata ? '1' : '0');

      try {
        const response = await axios.post(form.action, data, {
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
        });
        this.jobId = response.data.job_id;
        this.setStatus(response.data.status || 'queued');
        this.connectWs();
      } catch (err) {
        this.error = this.messageFrom(err);
        this.busy = false;
      }
    },

    connectWs() {
      if (!this.jobId || !('WebSocket' in window)) {
        this.poll();
        return;
      }
      const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${wsProto}//${window.location.host}/ws/jobs/${encodeURIComponent(this.jobId)}`;
      let settled = false;
      try {
        const ws = new WebSocket(wsUrl);
        ws.addEventListener('message', (event) => {
          try {
            const job = JSON.parse(event.data);
            if (this.applyJobPayload(job)) {
              settled = true;
              ws.close();
            }
          } catch (_err) {
            // Ignore malformed frames.
          }
        });
        ws.addEventListener('close', () => {
          if (!settled && this.busy) {
            this.poll();
          }
        });
        ws.addEventListener('error', () => {
          ws.close();
        });
      } catch (_err) {
        this.poll();
      }
    },

    applyJobPayload(job) {
      if (!job || !job.status) return false;
      this.setStatus(job.status);
      if (job.status === 'completed') {
        this.resultUrl = job.output_url;
        this.downloadUrl = job.download_url;
        if (job.comparison) {
          this.beforeUrl = job.comparison.original_url;
          this.beforeBytes = job.comparison.before_bytes;
          this.afterBytes = job.comparison.after_bytes;
          this.savedBytes = job.comparison.saved_bytes;
          this.savingsPercent = job.comparison.percent;
        }
        this.busy = false;
        return true;
      }
      if (job.status === 'failed') {
        this.error = job.error || 'Compression failed.';
        this.busy = false;
        return true;
      }
      return false;
    },

    async poll() {
      if (!this.jobId) {
        return;
      }
      try {
        const response = await axios.get(this.statusUrl());
        if (this.applyJobPayload(response.data)) {
          return;
        }
        this.pollTimer = setTimeout(() => this.poll(), 1500);
      } catch (err) {
        this.error = this.messageFrom(err);
        this.busy = false;
      }
    },

    statusUrl() {
      return this.statusUrlTemplate.replace('__JOB__', this.jobId);
    },

    setStatus(status) {
      this.status = status;
      if (status === 'completed') {
        this.statusClass = 'tag is-success';
      } else if (status === 'failed') {
        this.statusClass = 'tag is-danger';
      } else {
        this.statusClass = 'tag is-warning';
      }
    },

    resetOptions() {
      this.quality = 80;
      this.maxWidth = '';
      this.maxHeight = '';
      this.format = 'original';
      this.resizeMode = 'fit';
      this.autoRotate = true;
      this.grayscale = false;
      this.sharpen = false;
      this.keepMetadata = false;
    },

    formatSize(bytes) {
      if (!bytes && bytes !== 0) return '—';
      if (bytes < 1024) return `${bytes} B`;
      if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
      return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
    },

    messageFrom(err) {
      if (err.response && err.response.data && err.response.data.error) {
        return err.response.data.error;
      }
      return 'Request failed. Please try again.';
    },
  }));
});
