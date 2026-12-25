/* Company Documents Hub & Procurement Readiness Engine — Alpine.js Controller */
window.documentsHubApp = function (initialTab = "readiness") {
  return {
    activeTab: ["readiness", "vault", "requests", "entities"].includes(initialTab) ? initialTab : "readiness",
    tabs: [
      { id: "readiness", label: "Tableau de préparation" },
      { id: "vault", label: "Coffre & Dossiers" },
      { id: "requests", label: "Demandes & Renouvellements" },
      { id: "entities", label: "Entités & Secteurs" },
    ],
    priorityQueueDefs: [
      { key: "critical", label: "Critique (expirés ou absents)", dotClass: "bg-rose-400" },
      { key: "urgent", label: "Urgent (échéance proche / délai dépassé)", dotClass: "bg-amber-400" },
      { key: "upcoming", label: "À venir (90 j)", dotClass: "bg-cyan-400" },
      { key: "review_needed", label: "À vérifier (métadonnées / portée)", dotClass: "bg-indigo-400" },
      { key: "pending", label: "En cours (demandes soumises)", dotClass: "bg-emerald-400" },
    ],
    loading: false,
    uploading: false,
    toast: { message: "", kind: "ok" },
    readiness: { counts: {}, queues: {}, readiness_score_pct: 0, calendar_events: [] },
    catalog: { sectors: [], doc_types: [] },
    folders: [],
    documents: [],
    requests: [],
    entitiesData: { entities: [], sites: [], personnel: [], assets: [], products: [] },
    selectedFolderId: null,
    searchQuery: "",
    filterSector: "",
    uploadModalOpen: false,
    uploadForm: { file: null, document_type_code: "", scope_type: "company", issue_date: "", expiry_date: "", issuing_authority: "", replace_document_id: "" },
    selectedDoc: null,
    editDocForm: {},
    editEntity: null,

    async init() {
      await this.refreshAll();
    },

    notify(message, kind = "ok") {
      this.toast = { message, kind };
      setTimeout(() => { if (this.toast.message === message) this.toast.message = ""; }, 5000);
    },

    async refreshAll() {
      this.loading = true;
      try {
        await Promise.all([
          this.loadCatalog(),
          this.loadReadiness(),
          this.loadFolders(),
          this.loadDocuments(),
          this.loadRequests(),
          this.loadEntities(),
        ]);
      } catch (e) {
        this.notify(e.message || "Erreur lors du chargement du coffre.", "error");
      } finally {
        this.loading = false;
      }
    },

    async _fetchJson(url, opts = {}) {
      const res = await fetch(url, opts);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Erreur HTTP ${res.status}`);
      return data;
    },

    async loadCatalog() {
      this.catalog = await this._fetchJson("/api/documents/catalog");
    },
    async loadReadiness() {
      this.readiness = await this._fetchJson("/api/documents/readiness");
    },
    async loadFolders() {
      const data = await this._fetchJson("/api/documents/folders");
      this.folders = data.folders || [];
    },
    async loadDocuments() {
      const params = new URLSearchParams();
      if (this.selectedFolderId) params.set("folder_id", this.selectedFolderId);
      if (this.filterSector) params.set("sector_code", this.filterSector);
      if (this.searchQuery) params.set("q", this.searchQuery);
      const data = await this._fetchJson(`/api/documents/items?${params.toString()}`);
      this.documents = data.documents || [];
    },
    async loadRequests() {
      const data = await this._fetchJson("/api/documents/requests");
      this.requests = data.requests || [];
    },
    async loadEntities() {
      this.entitiesData = await this._fetchJson("/api/documents/entities");
    },

    openUploadModal() {
      this.uploadForm = { file: null, document_type_code: "", scope_type: "company", issue_date: "", expiry_date: "", issuing_authority: "", replace_document_id: "" };
      this.uploadModalOpen = true;
    },
    openReplaceVersion(doc) {
      this.selectedDoc = null;
      this.uploadForm = {
        file: null,
        document_type_code: doc.document_type_code || "",
        scope_type: doc.scope_type || "company",
        issue_date: "",
        expiry_date: "",
        issuing_authority: doc.issuing_authority || "",
        replace_document_id: doc.id,
      };
      this.uploadModalOpen = true;
    },

    async submitUpload() {
      if (!this.uploadForm.file) {
        this.notify("Sélectionnez un fichier avant d'envoyer.", "error");
        return;
      }
      this.uploading = true;
      try {
        const fd = new FormData();
        fd.append("file", this.uploadForm.file);
        for (const k of ["document_type_code", "scope_type", "issue_date", "expiry_date", "issuing_authority", "replace_document_id"]) {
          if (this.uploadForm[k]) fd.append(k, this.uploadForm[k]);
        }
        if (this.selectedFolderId && !this.uploadForm.replace_document_id) {
          fd.append("folder_id", this.selectedFolderId);
        }
        const data = await this._fetchJson("/api/documents/upload", { method: "POST", body: fd });
        this.uploadModalOpen = false;
        this.notify(data.duplicate_detected ? "Fichier enregistré (doublon SHA-256 détecté)." : "Document enregistré — vérifiez les métadonnées.");
        await this.refreshAll();
        if (data.document) this.openDocDetail(data.document);
      } catch (e) {
        this.notify(e.message, "error");
      } finally {
        this.uploading = false;
      }
    },

    openDocDetail(doc) {
      this.selectedDoc = doc;
      this.editDocForm = {
        issue_date: doc.issue_date || "",
        expiry_date: doc.expiry_date || "",
        next_review_date: doc.next_review_date || "",
        estimated_lead_time_days: doc.estimated_lead_time_days ?? "",
        activity_covered: doc.activity_covered || "",
      };
    },
    openDocById(docId) {
      const found = this.documents.find((d) => d.id === docId);
      if (found) this.openDocDetail(found);
      else this.activeTab = "vault";
    },
    async saveDocChanges(confirmVerify = false) {
      if (!this.selectedDoc) return;
      try {
        const body = {
          issue_date: this.editDocForm.issue_date || null,
          expiry_date: this.editDocForm.expiry_date || null,
          next_review_date: this.editDocForm.next_review_date || null,
          estimated_lead_time_days: this.editDocForm.estimated_lead_time_days ? Number(this.editDocForm.estimated_lead_time_days) : null,
          activity_covered: this.editDocForm.activity_covered || "",
        };
        if (confirmVerify) body.verification_status = "confirmed";
        await this._fetchJson(`/api/documents/items/${this.selectedDoc.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        this.selectedDoc = null;
        this.notify(confirmVerify ? "Document confirmé et vérifié." : "Métadonnées mises à jour.");
        await this.refreshAll();
      } catch (e) {
        this.notify(e.message, "error");
      }
    },

    async promptNewFolder() {
      const name = window.prompt("Nom du nouveau dossier :");
      if (!name || !name.trim()) return;
      try {
        await this._fetchJson("/api/documents/folders", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ display_name: name.trim(), parent_id: this.selectedFolderId || null }),
        });
        await this.loadFolders();
        this.notify("Dossier créé.");
      } catch (e) {
        this.notify(e.message, "error");
      }
    },
    async promptRenameFolder(folder) {
      const name = window.prompt("Nouveau nom (les règles fiscales/légales restent liées) :", folder.display_name);
      if (!name || !name.trim()) return;
      try {
        await this._fetchJson(`/api/documents/folders/${folder.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ display_name: name.trim() }),
        });
        await this.loadFolders();
        this.notify("Dossier renommé.");
      } catch (e) {
        this.notify(e.message, "error");
      }
    },

    async startRequest(docTypeCode, documentId = null) {
      try {
        await this._fetchJson("/api/documents/requests", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ document_type_code: docTypeCode, document_id: documentId }),
        });
        this.activeTab = "requests";
        await this.refreshAll();
        this.notify("Demande préparée — vous pouvez télécharger le brouillon.");
      } catch (e) {
        this.notify(e.message, "error");
      }
    },
    async transitionRequest(reqId, newStatus) {
      try {
        await this._fetchJson(`/api/documents/requests/${reqId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: newStatus }),
        });
        await this.refreshAll();
        this.notify("Statut de la demande mis à jour.");
      } catch (e) {
        this.notify(e.message, "error");
      }
    },

    openEditEntity(ent) {
      this.editEntity = { ...ent, sectors: [...(ent.sectors || [])] };
    },
    async saveEntity() {
      if (!this.editEntity) return;
      try {
        const res = await this._fetchJson(`/api/documents/entities/${this.editEntity.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(this.editEntity),
        });
        this.editEntity = null;
        this.notify(`Entité mise à jour (${res.flagged_documents || 0} document(s) signalé(s) à revoir).`);
        await this.refreshAll();
      } catch (e) {
        this.notify(e.message, "error");
      }
    },

    sectorLabel(code) {
      const m = (this.catalog.sectors || []).find((s) => s.code === code);
      return m ? m.label : code;
    },
    stageLabel(st) {
      const map = {
        bid_submission: "Dépôt de l'offre",
        provisional_award: "Attribution (Art. 43 / BDC)",
        pre_mobilisation: "Avant démarrage",
        execution: "Exécution",
        renewal: "Renouvellement",
      };
      return map[st] || st;
    },
    statusLabel(st) {
      const map = {
        compliant: "Conforme",
        expired: "Expiré",
        max_age_exceeded: "Âge dépassé",
        expiring_before_required_stage: "Expire avant échéance",
        awaiting_verification: "À vérifier",
        missing_from_hub: "Absent du coffre",
        pending_issuance_or_renewal: "En cours",
      };
      return map[st] || st || "À vérifier";
    },
    statusBadgeClass(st) {
      if (st === "compliant") return "bg-emerald-500/15 text-emerald-300 border-emerald-500/30";
      if (["expired", "max_age_exceeded", "expiring_before_required_stage", "missing_from_hub"].includes(st)) {
        return "bg-rose-500/15 text-rose-300 border-rose-500/30";
      }
      if (st === "pending_issuance_or_renewal") return "bg-cyan-500/15 text-cyan-300 border-cyan-500/30";
      return "bg-amber-500/15 text-amber-300 border-amber-500/30";
    },
  };
};
