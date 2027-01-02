/* Company Documents Hub & Procurement Readiness Engine — Alpine.js Controller (v3)
 * - Initializes shared Alpine.store('app') auth so navbar, admin links, bell & profile always load.
 * - Uses semantic dual-theme `.hub-badge--*` classes (WCAG AA >= 4.5:1 in light & dark modes).
 */
window.documentsHubApp = function (initialTab = "readiness") {
  return {
    activeTab: ["readiness", "dossiers", "vault", "requests", "entities", "audit"].includes(initialTab) ? initialTab : "readiness",
    returnToUrl: "",
    returnToLabel: "",
    priorityQueueDefs: [
      { key: "critical", label: "Critique (expirés ou absents)", dotColor: "#f43f5e" },
      { key: "urgent", label: "Urgent (échéance proche / délai dépassé)", dotColor: "#f59e0b" },
      { key: "upcoming", label: "À venir (90 j)", dotColor: "#06b6d4" },
      { key: "review_needed", label: "À vérifier (métadonnées / portée)", dotColor: "#6366f1" },
      { key: "pending", label: "En cours (demandes soumises)", dotColor: "#10b981" },
    ],
    scopeSections: [
      { key: "sites", label: "Sites & Établissements", hint: "ONSSA, AMMPS, laboratoires, agences", kinds: [{ v: "branch", l: "Agence / Site" }, { v: "kitchen", l: "Cuisine / Traiteur" }, { v: "warehouse", l: "Entrepôt" }, { v: "lab", l: "Laboratoire" }] },
      { key: "personnel", label: "Personnel & Experts", hint: "Cartes agents, visites 6 mois, PASSI, signataires", kinds: [{ v: "signatory", l: "Signataire" }, { v: "food_handler", l: "Manipulateur aliments" }, { v: "security_agent", l: "Agent de sécurité" }, { v: "auditor", l: "Auditeur PASSI" }, { v: "driver", l: "Chauffeur" }, { v: "technical_expert", l: "Expert technique" }] },
      { key: "assets", label: "Véhicules & Équipements", hint: "Cartes transport, visites techniques, engins", kinds: [{ v: "vehicle", l: "Véhicule / Camion" }, { v: "refrigerated_vehicle", l: "Véhicule frigorifique" }, { v: "lifting_equipment", l: "Engin de levage" }, { v: "lab_instrument", l: "Instrument calibré" }] },
      { key: "products", label: "Produits & Modèles", hint: "DM AMMPS 5 ans, agréments ANRT, OEM", kinds: [{ v: "medical_device", l: "Dispositif médical" }, { v: "pharmaceutical", l: "Produit pharma (AMM)" }, { v: "telecom_terminal", l: "Terminal télécom (ANRT)" }, { v: "it_hardware", l: "Matériel IT / OEM" }] },
    ],
    loading: false,
    uploading: false,
    dragOver: false,
    showPreview: false,
    onboardDismissed: (() => { try { return localStorage.getItem("bergag_docs_onboard_dismissed") === "1"; } catch (e) { return false; } })(),
    toast: { message: "", kind: "ok" },
    readiness: { counts: {}, queues: {}, readiness_score_pct: 0, calendar_events: [] },
    catalog: { sectors: [], doc_types: [] },
    folders: [],
    dossiers: [],
    dossierYears: [],
    activeDossierCount: 0,
    dossierFilters: { kind: "all", lifecycle: "all", year: "", outcome: "all", q: "" },
    activeDossierWorkspace: null,
    workspaceDocs: [],
    workspaceEnvelopeId: null,
    docScopeFilter: "permanent",
    showAllQueues: false,
    triageQueue: { files: [], destination: "permanent", dossier_folder_id: "" },
    returnToUploadAfterDossier: false,
    documents: [],
    requests: [],
    requestViewFilter: "active",
    startingRequest: false,
    auditLogs: [],
    entitiesData: { entities: [], sites: [], personnel: [], assets: [], products: [] },
    selectedFolderId: null,
    searchQuery: "",
    filterSector: "",
    criticalProcFilter: "all",
    criticalCollapsed: {},
    uploadModalOpen: false,
    uploadForm: { file: null, destination: "permanent", title: "", document_type_code: "", scope_type: "", sector_code: "", certificate_number: "", issue_date: "", expiry_date: "", issuing_authority: "", activity_covered: "", amount_mad: "", dossier_folder_id: "", is_tender_specific: false, is_signed_final: false, allow_ai_ocr: true, replace_document_id: "" },
    selectedDoc: null,
    docVersions: [],
    editDocForm: {},
    editEntity: null,
    folderModal: { open: false, folderId: null, name: "" },
    dossierModal: { open: false, id: null, kind: "ao", is_historical: true, reference: "", buyer_name: "", display_name: "", year: new Date().getFullYear(), outcome: "won", submission_date: "", award_amount_mad: "", envelope_mode: "3_env", sector_code: "", notes: "" },
    scopeModal: { open: false, key: "sites", label: "", name: "", kind: "", identifier: "", kinds: [] },

    visibleTabs() {
      const base = [
        { id: "readiness", label: "Conformité" },
        { id: "vault", label: "Coffre permanent" },
        { id: "dossiers", label: "Dossiers AO / BDC" },
        { id: "requests", label: "Démarches" },
        { id: "entities", label: "Entreprise" },
      ];
      if (this.$store?.app?.currentUser?.role === "admin") {
        base.push({ id: "audit", label: "Journal d'audit" });
      }
      return base;
    },

    _validTabs: ["readiness", "dossiers", "vault", "requests", "entities", "audit"],
    _popstateBound: false,
    _baseTitle: "Coffre Documentaire & Conformité — Mostachar",

    tabHref(tab) {
      const t = this._validTabs.includes(tab) ? tab : "readiness";
      return t === "readiness" ? "/documents" : `/documents/${t}`;
    },

    _folderUrlToken(folderId) {
      if (!folderId) return "";
      const f = (this.folders || []).find((x) => x.id === folderId);
      return (f && f.taxonomy_code) ? f.taxonomy_code : folderId;
    },

    _buildUrl(tab = this.activeTab) {
      const base = this.tabHref(tab);
      const params = new URLSearchParams();
      if (tab === "readiness" && this.criticalProcFilter && this.criticalProcFilter !== "all") {
        params.set("proc", this.criticalProcFilter);
      } else if (tab === "requests" && this.requestViewFilter && this.requestViewFilter !== "active") {
        params.set("status", this.requestViewFilter);
      } else if (tab === "dossiers") {
        if (this.activeDossierWorkspace?.dossier?.id) {
          params.set("dossier", this.activeDossierWorkspace.dossier.id);
        } else {
          if (this.dossierFilters.kind && this.dossierFilters.kind !== "all") params.set("kind", this.dossierFilters.kind);
          if (this.dossierFilters.lifecycle && this.dossierFilters.lifecycle !== "all") params.set("lifecycle", this.dossierFilters.lifecycle);
          if (this.dossierFilters.year) params.set("year", String(this.dossierFilters.year));
          if (this.dossierFilters.outcome && this.dossierFilters.outcome !== "all") params.set("outcome", this.dossierFilters.outcome);
          if ((this.dossierFilters.q || "").trim()) params.set("q", this.dossierFilters.q.trim());
        }
      } else if (tab === "vault") {
        const folderToken = this._folderUrlToken(this.selectedFolderId);
        if (folderToken) params.set("folder", folderToken);
        if (this.docScopeFilter && this.docScopeFilter !== "permanent") params.set("scope", this.docScopeFilter);
        if (this.filterSector) params.set("sector", this.filterSector);
        if ((this.searchQuery || "").trim()) params.set("q", this.searchQuery.trim());
      }
      if (this._explicitReturnTo) {
        params.set("return_to", this._explicitReturnTo);
      }
      const qs = params.toString();
      return qs ? `${base}?${qs}` : base;
    },

    _updateDocumentTitle() {
      const tabObj = this.visibleTabs().find((t) => t.id === this.activeTab);
      if (typeof document !== "undefined") {
        document.title = tabObj && this.activeTab !== "readiness"
          ? `${tabObj.label} · ${this._baseTitle}`
          : this._baseTitle;
      }
    },

    syncUrl({ replace = false } = {}) {
      if (typeof window === "undefined" || !window.history) return;
      const target = this._buildUrl(this.activeTab);
      const current = `${window.location.pathname}${window.location.search || ""}`;
      if (current === target) {
        this._updateDocumentTitle();
        return;
      }
      if (replace) window.history.replaceState({ tab: this.activeTab }, "", target);
      else window.history.pushState({ tab: this.activeTab }, "", target);
      this._updateDocumentTitle();
    },

    _parseTabFromLocation() {
      const path = (window.location.pathname || "").replace(/\/+$/, "");
      const m = path.match(/^\/documents\/([^/]+)$/);
      if (m && this._validTabs.includes(m[1].toLowerCase())) {
        return m[1].toLowerCase();
      }
      const params = new URLSearchParams(window.location.search || "");
      const tabParam = (params.get("tab") || "").toLowerCase();
      if (this._validTabs.includes(tabParam)) return tabParam;
      return "readiness";
    },

    _applyQueryFiltersFromParams(params) {
      if (!params) return;
      const proc = (params.get("proc") || "").toLowerCase();
      this.criticalProcFilter = ["ao", "bdc"].includes(proc) ? proc : "all";
      const status = (params.get("status") || "").toLowerCase();
      this.requestViewFilter = ["closed", "all"].includes(status) ? status : "active";
      this.filterSector = (params.get("sector") || "").trim();
      this.searchQuery = (params.get("q") || "").trim();
      const scope = (params.get("scope") || "").toLowerCase();
      this.docScopeFilter = ["permanent", "dossier", "all"].includes(scope) ? scope : "permanent";
      const dKind = (params.get("kind") || "").toLowerCase();
      if (["all", "ao", "bdc"].includes(dKind)) this.dossierFilters.kind = dKind;
      const dLife = (params.get("lifecycle") || "").toLowerCase();
      if (["all", "active", "historical"].includes(dLife)) this.dossierFilters.lifecycle = dLife;
      const dYear = (params.get("year") || "").trim();
      if (dYear) this.dossierFilters.year = dYear;
      const dOutcome = (params.get("outcome") || "").toLowerCase();
      if (dOutcome) this.dossierFilters.outcome = dOutcome;
      if (this.activeTab === "dossiers" && params.get("q")) this.dossierFilters.q = params.get("q").trim();
    },

    scrollActiveTabIntoView() {
      const run = () => {
        if (typeof document === "undefined") return;
        const el = document.querySelector('nav[aria-label="Sous-pages du coffre documentaire"] [aria-current="page"]');
        if (el && typeof el.scrollIntoView === "function") {
          try { el.scrollIntoView({ inline: "center", block: "nearest", behavior: "auto" }); } catch (_) {}
        }
      };
      if (typeof this.$nextTick === "function") this.$nextTick(run);
      else setTimeout(run, 0);
    },
    async navigateTab(tab, { replace = false, push = true } = {}) {
      let target = this._validTabs.includes(tab) ? tab : "readiness";
      const role = this.$store?.app?.currentUser?.role;
      if (target === "audit" && role !== "admin") {
        target = "readiness";
        replace = true;
      }
      const changed = this.activeTab !== target;
      this.activeTab = target;
      this.scrollActiveTabIntoView();
      if (push || replace) {
        this.syncUrl({ replace: replace || !changed });
      }
      if (target === "audit" && role === "admin") {
        await this.loadAudit();
      }
      if (target === "dossiers") {
        await this.loadDossiers();
      }
    },

    _explicitReturnTo: "",

    _resolveBackLabel(url) {
      if (typeof window !== "undefined" && typeof window.bergagDocumentsBackLabel === "function") {
        return window.bergagDocumentsBackLabel(url);
      }
      const raw = String(url || "");
      const mPid = raw.match(/\/(dossier|ao|avis)\/([0-9]+)/);
      if (mPid) return `Retour au dossier #${mPid[2]}`;
      if (raw.startsWith("/pipeline")) return "Retour à Mes Dossiers";
      if (raw.startsWith("/radar")) return "Retour au Radar";
      if (raw.startsWith("/tuner")) return "Retour aux Paramètres";
      if (raw === "/" || raw.startsWith("/app") || raw.startsWith("/offres")) return "Retour aux Offres";
      return "Retour";
    },

    goBack(event) {
      if (event) event.preventDefault();
      const target = this.returnToUrl || "/";
      if (typeof window !== "undefined" && typeof window.bergagGoBack === "function") {
        window.bergagGoBack(target, event?.currentTarget || null);
        return;
      }
      window.location.assign(target);
    },

    onTabLinkClick(event, tab) {
      // Allow browser-native open-in-new-tab / modified clicks on <a href>
      if (event && (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0)) {
        return;
      }
      if (event) event.preventDefault();
      // Replace history entry so PWA/mobile/desktop Back exits /documents cleanly instead of looping across tabs
      this.navigateTab(tab, { replace: true });
    },

    async selectFolder(folderId) {
      this.selectedFolderId = folderId || null;
      this.syncUrl({ replace: false });
      await this.loadDocuments();
    },

    setCriticalProcFilter(proc) {
      this.criticalProcFilter = ["ao", "bdc"].includes(proc) ? proc : "all";
      this.syncUrl({ replace: true });
    },

    setRequestViewFilter(mode) {
      this.requestViewFilter = ["closed", "all"].includes(mode) ? mode : "active";
      this.syncUrl({ replace: true });
    },

    async _handlePopState() {
      const nextTab = this._parseTabFromLocation();
      const params = new URLSearchParams(window.location.search || "");
      this._applyQueryFiltersFromParams(params);
      const folderCode = (params.get("folder") || "").trim();
      if (nextTab === "vault") {
        const match = folderCode
          ? (this.folders || []).find(
              (f) => f.id === folderCode || f.taxonomy_code === folderCode || (f.display_name || "").toLowerCase() === folderCode.toLowerCase()
            )
          : null;
        this.selectedFolderId = match ? match.id : null;
        await this.loadDocuments();
      }
      await this.navigateTab(nextTab, { push: false, replace: false });
      this._updateDocumentTitle();
    },

    async init() {
      // CRITICAL: hydrate shared auth store so navbar, admin menu, bell & profile render on /documents
      window.__bergagPullRefreshHandler = () => this.refreshAll();
      if (typeof document !== "undefined" && document.title) {
        this._baseTitle = document.title;
      }
      const ok = await Alpine.store("app").initAuth({ requireAuth: true });
      if (!ok) return;
      const params = new URLSearchParams(window.location.search || "");
      const rawRet = (params.get("return_to") || "").trim();
      const isSafeRet = Boolean(
        rawRet && rawRet.startsWith("/") && !rawRet.startsWith("//") && !/^\/documents(\/|$|\?)/.test(rawRet)
      );
      if (isSafeRet) {
        this._explicitReturnTo = rawRet;
        this.returnToUrl = rawRet;
      } else if (typeof window !== "undefined" && typeof window.bergagGetDocumentsOriginUrl === "function") {
        this.returnToUrl = window.bergagGetDocumentsOriginUrl("/");
      } else {
        this.returnToUrl = "/";
      }
      this.returnToLabel = this._resolveBackLabel(this.returnToUrl);
      this.activeTab = this._parseTabFromLocation();
      if (this.activeTab === "audit" && Alpine.store("app").currentUser?.role !== "admin") {
        this.activeTab = "readiness";
      }
      this.scrollActiveTabIntoView();
      this._applyQueryFiltersFromParams(params);
      await this.refreshAll();
      await this.applyDeepLinkParams(params);
      if (this.activeTab === "audit" && Alpine.store("app").currentUser?.role === "admin") {
        await this.loadAudit();
      }
      // Canonicalize URL (e.g. ?tab=vault -> /documents/vault, /documents/readiness -> /documents)
      if (!params.get("doc") && !params.get("action") && !this.returnToUrl) {
        this.syncUrl({ replace: true });
      } else {
        this._updateDocumentTitle();
      }
      if (!this._popstateBound && typeof window !== "undefined") {
        this._popstateBound = true;
        window.addEventListener("popstate", () => { this._handlePopState(); });
      }
    },

    async applyDeepLinkParams(params) {
      if (!params) return;
      const folderCode = (params.get("folder") || "").trim();
      const dossierParam = (params.get("dossier") || "").trim();
      const docType = (params.get("doc") || "").trim();
      const action = (params.get("action") || "").trim();
      if (dossierParam) {
        await this.openDossierWorkspace(dossierParam);
      } else if (folderCode && this.folders.length) {
        const matchFolder = this.folders.find(
          (f) => f.id === folderCode || f.taxonomy_code === folderCode || (f.display_name || "").toLowerCase() === folderCode.toLowerCase()
        );
        if (matchFolder) {
          if (matchFolder.is_dossier_folder) {
            await this.openDossierWorkspace(matchFolder.is_dossier_root ? matchFolder.id : matchFolder.parent_id, matchFolder.is_dossier_root ? null : matchFolder.id);
          } else {
            this.selectedFolderId = matchFolder.id;
            this.activeTab = "vault";
            await this.loadDocuments();
          }
        }
      }
      if (action === "upload" || action === "renew") {
        const userRole = Alpine.store("app")?.currentUser?.role || "viewer";
        if (userRole === "viewer") {
          this.notify("Votre profil Observateur ne permet pas de téléverser ou renouveler des documents. Demandez l'accès à un administrateur.", "error");
          return;
        }
        let existing = docType ? this.documents.find((d) => d.document_type_code === docType) : null;
        // Fallback lookup across all active documents (avoids duplicate upload when a folder filter hid v1!)
        if (!existing && docType) {
          try {
            const checkRes = await this._fetchJson(`/api/documents/items?document_type_code=${encodeURIComponent(docType)}`);
            existing = (checkRes.documents || [])[0] || null;
          } catch (_) {}
        }
        if (action === "renew" && existing) {
          this.openReplaceVersion(existing);
        } else {
          this.openUploadModal(docType || "", existing ? existing.id : "");
        }
      } else if (action === "guide" && docType) {
        this.activeTab = "requests";
      } else if (docType && this.documents.length) {
        const found = this.documents.find((d) => d.document_type_code === docType);
        if (found) await this.openDocDetail(found);
      }
    },

    dismissOnboarding() {
      this.onboardDismissed = true;
      try { localStorage.setItem("bergag_docs_onboard_dismissed", "1"); } catch (e) {}
    },

    notify(message, kind = "ok") {
      this.toast = { message, kind };
      setTimeout(() => { if (this.toast.message === message) this.toast.message = ""; }, 5000);
    },

    async refreshAll() {
      this.loading = true;
      try {
        // Load folders sequentially after readiness so initial bootstrap never races in parallel
        await this.loadCatalog();
        await this.loadReadiness();
        await Promise.all([this.loadFolders(), this.loadDossiers(), this.loadDocuments(), this.loadRequests(), this.loadEntities()]);
        if (this.activeDossierWorkspace?.dossier?.id) {
          await this.openDossierWorkspace(this.activeDossierWorkspace.dossier.id, this.workspaceEnvelopeId);
        }
      } catch (e) {
        this.notify(e.message || "Erreur lors du chargement du coffre.", "error");
      } finally {
        this.loading = false;
      }
    },

    async _fetchJson(url, opts = {}) {
      const merged = { credentials: "same-origin", ...opts };
      const res = await fetch(url, merged);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Erreur HTTP ${res.status}`);
      return data;
    },

    async loadCatalog() { this.catalog = await this._fetchJson("/api/documents/catalog"); },
    async loadReadiness() { this.readiness = await this._fetchJson("/api/documents/readiness"); },
    async loadFolders() { this.folders = (await this._fetchJson("/api/documents/folders")).folders || []; },
    async loadDossiers() {
      const params = new URLSearchParams();
      if (this.dossierFilters.kind && this.dossierFilters.kind !== "all") params.set("kind", this.dossierFilters.kind);
      if (this.dossierFilters.lifecycle && this.dossierFilters.lifecycle !== "all") params.set("lifecycle", this.dossierFilters.lifecycle);
      if (this.dossierFilters.year) params.set("year", String(this.dossierFilters.year));
      if (this.dossierFilters.outcome && this.dossierFilters.outcome !== "all") params.set("outcome", this.dossierFilters.outcome);
      if ((this.dossierFilters.q || "").trim()) params.set("q", this.dossierFilters.q.trim());
      const res = await this._fetchJson(`/api/documents/dossiers?${params.toString()}`);
      this.dossiers = res.dossiers || [];
      this.dossierYears = res.years || [];
      if (typeof res.active_dossier_count === "number") this.activeDossierCount = res.active_dossier_count;
    },
    async openDossierWorkspace(dossierId, envelopeId = null) {
      if (!dossierId) return;
      try {
        const ws = await this._fetchJson(`/api/documents/dossiers/${dossierId}/checklist`);
        this.activeDossierWorkspace = ws;
        this.workspaceEnvelopeId = envelopeId || null;
        this.activeTab = "dossiers";
        await this.loadWorkspaceDocs();
        this.syncUrl({ replace: true });
      } catch (e) {
        this.notify(e.message || "Impossible d'ouvrir ce dossier.", "error");
      }
    },
    async loadWorkspaceDocs() {
      if (!this.activeDossierWorkspace?.dossier?.id) {
        this.workspaceDocs = [];
        return;
      }
      const targetId = this.workspaceEnvelopeId || this.activeDossierWorkspace.dossier.id;
      const data = await this._fetchJson(`/api/documents/items?folder_id=${encodeURIComponent(targetId)}&doc_scope=all`);
      this.workspaceDocs = data.documents || [];
    },
    async switchWorkspaceEnvelope(envId) {
      this.workspaceEnvelopeId = envId || null;
      await this.loadWorkspaceDocs();
    },
    closeDossierWorkspace() {
      this.activeDossierWorkspace = null;
      this.workspaceDocs = [];
      this.workspaceEnvelopeId = null;
      this.syncUrl({ replace: true });
      this.loadDossiers();
    },
    checklistStateLabel(st) {
      return ({
        ready: "Prête · Auto-liée",
        pending_review: "À valider",
        expiring: "Expire bientôt",
        expired: "Expirée",
        missing: "Manquante",
        restricted: "Confidentiel",
      })[st] || st;
    },
    checklistStateBadgeClass(st) {
      if (st === "ready") return "hub-badge hub-badge--ok";
      if (st === "expired" || st === "missing") return "hub-badge hub-badge--danger";
      if (st === "pending_review" || st === "restricted") return "hub-badge hub-badge--info";
      return "hub-badge hub-badge--warn";
    },
    setUploadDestination(dest) {
      this.uploadForm.destination = dest === "dossier" ? "dossier" : "permanent";
      this.uploadForm.is_tender_specific = this.uploadForm.destination === "dossier";
      if (this.uploadForm.destination === "permanent") {
        this.uploadForm.dossier_folder_id = "";
      }
    },
    openInlineNewDossierFromUpload() {
      this.returnToUploadAfterDossier = true;
      this.uploadModalOpen = false;
      this.openDossierModal(null);
    },
    isFolderDossier(fid) {
      if (!fid) return false;
      const f = (this.folders || []).find((x) => x.id === fid);
      return Boolean(f && f.is_dossier_folder);
    },
    permanentFolders() {
      return (this.folders || []).filter((f) => !f.is_dossier_folder);
    },
    dossierRootFolders() {
      return (this.folders || []).filter((f) => f.is_dossier_root);
    },
    dossierChildFolders(parentId) {
      return (this.folders || []).filter((f) => f.is_dossier_folder && !f.is_dossier_root && f.parent_id === parentId);
    },
    selectedFolderObj() {
      if (!this.selectedFolderId) return null;
      return (this.folders || []).find((f) => f.id === this.selectedFolderId) || null;
    },
    selectedDossierRoot() {
      const cur = this.selectedFolderObj();
      if (!cur || !cur.is_dossier_folder) return null;
      if (cur.is_dossier_root) return cur;
      return (this.folders || []).find((f) => f.id === cur.parent_id) || cur;
    },
    selectedDossierEnvelopes() {
      const root = this.selectedDossierRoot();
      if (!root) return [];
      return this.dossierChildFolders(root.id);
    },
    async setDocScopeFilter(scope) {
      this.docScopeFilter = ["permanent", "dossier", "all"].includes(scope) ? scope : "permanent";
      if (this.docScopeFilter === "permanent" && this.isFolderDossier(this.selectedFolderId)) {
        this.selectedFolderId = null;
      }
      this.syncUrl({ replace: true });
      await this.loadDocuments();
    },
    async loadDocuments() {
      const params = new URLSearchParams();
      if (this.selectedFolderId) params.set("folder_id", this.selectedFolderId);
      if (this.selectedFolderId && this.isFolderDossier(this.selectedFolderId)) {
        params.set("doc_scope", "all");
      } else {
        params.set("doc_scope", this.docScopeFilter || "permanent");
      }
      if (this.filterSector) params.set("sector_code", this.filterSector);
      if (this.searchQuery) params.set("q", this.searchQuery);
      const data = await this._fetchJson(`/api/documents/items?${params.toString()}`);
      this.documents = data.documents || [];
      if (typeof data.active_dossier_count === "number") this.activeDossierCount = data.active_dossier_count;
      this.restrictedHiddenCount = Number(data.restricted_hidden_count || 0);
      this.restrictedBySensitivity = data.restricted_by_sensitivity || {};
    },
    restrictedHiddenCount: 0,
    restrictedBySensitivity: {},
    canVerifySelectedDoc() {
      const app = Alpine.store("app");
      const u = app?.currentUser;
      if (!u) return false;
      if (u.role === "admin" || app?.hasPermission?.("documents:verify")) return true;
      const sens = String(this.selectedDoc?.sensitivity_level || "standard").toLowerCase();
      if (sens === "financial_legal") return Boolean(app?.hasPermission?.("documents:verify_finance"));
      if (sens === "strict_hr_payroll" || sens === "sensitive_hr") return Boolean(app?.hasPermission?.("documents:verify_hr"));
      if (sens === "bid_technical_hr") return Boolean(app?.hasPermission?.("documents:verify_hr") || app?.hasPermission?.("documents:verify_tech"));
      return Boolean(app?.hasPermission?.("documents:verify_tech") || app?.hasPermission?.("documents:verify_finance") || app?.hasPermission?.("documents:verify_hr"));
    },
    async loadRequests() { this.requests = (await this._fetchJson("/api/documents/requests")).requests || []; },
    async loadEntities() { this.entitiesData = await this._fetchJson("/api/documents/entities"); },
    async loadAudit() {
      try { this.auditLogs = (await this._fetchJson("/api/documents/audit")).logs || []; }
      catch { this.auditLogs = []; }
    },

    async handleBulkDrop(ev) {
      this.dragOver = false;
      if (ev.dataTransfer?.files?.length) await this.handleBulkFiles(ev.dataTransfer.files);
    },
    async handleBulkFiles(fileList) {
      const files = Array.from(fileList || []);
      if (!files.length) return;
      // If dropped directly inside an open Dossier Workspace, upload straight into that dossier
      if (this.activeTab === "dossiers" && this.activeDossierWorkspace?.dossier?.id) {
        const targetId = this.workspaceEnvelopeId || this.activeDossierWorkspace.dossier.id;
        this.uploading = true;
        let ok = 0, fail = 0;
        for (const f of files) {
          try {
            const fd = new FormData();
            fd.append("file", f);
            fd.append("allow_ai_ocr", "true");
            fd.append("dossier_folder_id", targetId);
            fd.append("is_tender_specific", "true");
            await this._fetchJson("/api/documents/upload", { method: "POST", body: fd });
            ok++;
          } catch { fail++; }
        }
        this.uploading = false;
        await this.refreshAll();
        this.notify(`${ok} fichier(s) ajouté(s) au dossier${fail ? `, ${fail} refusé(s)` : ""}.`);
        return;
      }
      // On Conformité / Vault: stage files and ask user explicitly (Permanent vs AO/BDC) before saving!
      this.triageQueue = {
        files,
        destination: this.isFolderDossier(this.selectedFolderId) ? "dossier" : "permanent",
        dossier_folder_id: this.isFolderDossier(this.selectedFolderId) ? this.selectedFolderId : "",
      };
    },
    cancelTriageQueue() {
      this.triageQueue = { files: [], destination: "permanent", dossier_folder_id: "" };
    },
    async confirmTriageUpload() {
      const q = this.triageQueue;
      if (!q.files || !q.files.length) return;
      if (q.destination === "dossier" && !q.dossier_folder_id) {
        return this.notify("Choisissez un dossier AO / BDC cible ou basculez vers Coffre permanent.", "error");
      }
      this.uploading = true;
      let ok = 0, fail = 0, maxSynced = 0;
      for (const f of q.files) {
        try {
          const fd = new FormData();
          fd.append("file", f);
          fd.append("allow_ai_ocr", "true");
          if (q.destination === "dossier") {
            fd.append("dossier_folder_id", q.dossier_folder_id);
            fd.append("is_tender_specific", "true");
          } else if (this.selectedFolderId && !this.isFolderDossier(this.selectedFolderId)) {
            fd.append("folder_id", this.selectedFolderId);
          }
          const res = await this._fetchJson("/api/documents/upload", { method: "POST", body: fd });
          if (Number(res.synced_active_dossiers_count || 0) > maxSynced) {
            maxSynced = Number(res.synced_active_dossiers_count || 0);
          }
          ok++;
        } catch { fail++; }
      }
      const dest = q.destination;
      const targetDossierId = q.dossier_folder_id;
      this.triageQueue = { files: [], destination: "permanent", dossier_folder_id: "" };
      this.uploading = false;
      await this.refreshAll();
      if (dest === "dossier" && targetDossierId) {
        await this.openDossierWorkspace(targetDossierId);
        this.notify(`${ok} fichier(s) classé(s) dans ce dossier AO/BDC${fail ? `, ${fail} refusé(s)` : ""}.`);
      } else {
        this.activeTab = "vault";
        const syncMsg = maxSynced > 0 ? ` · lié(s) automatiquement à ${maxSynced} dossier(s) actif(s)` : "";
        this.notify(`${ok} pièce(s) ajoutée(s) au Coffre permanent${syncMsg}${fail ? `, ${fail} refusé(s)` : ""}.`);
      }
    },

    openUploadModal(presetDocType = "", replaceDocId = "", dossierId = "") {
      const autoDossier = dossierId || (!replaceDocId && this.isFolderDossier(this.selectedFolderId) ? this.selectedFolderId : "");
      this.uploadForm = {
        file: null,
        destination: autoDossier ? "dossier" : "permanent",
        title: "",
        document_type_code: presetDocType,
        scope_type: "",
        sector_code: "",
        certificate_number: "",
        issue_date: "",
        expiry_date: "",
        issuing_authority: "",
        activity_covered: "",
        amount_mad: "",
        dossier_folder_id: autoDossier,
        is_tender_specific: Boolean(autoDossier),
        is_signed_final: false,
        allow_ai_ocr: true,
        replace_document_id: replaceDocId,
      };
      this.uploadModalOpen = true;
    },
    openUploadForDossier(dossierId, presetDocType = "") {
      this.openUploadModal(presetDocType, "", dossierId);
    },
    openReplaceVersion(doc) {
      this.selectedDoc = null;
      this.openUploadModal(doc.document_type_code || "", doc.id);
      this.uploadForm.issuing_authority = doc.issuing_authority || "";
      this.uploadForm.title = doc.title || "";
      this.uploadForm.certificate_number = doc.certificate_number || "";
      this.uploadForm.sector_code = doc.sector_code || "";
    },

    async submitUpload() {
      if (!this.uploadForm.file) return this.notify("Sélectionnez un fichier.", "error");
      if (!this.uploadForm.replace_document_id && this.uploadForm.destination === "dossier" && !this.uploadForm.dossier_folder_id) {
        return this.notify("Sélectionnez un dossier AO / BDC cible (ou cliquez + Créer).", "error");
      }
      this.uploading = true;
      try {
        const fd = new FormData();
        fd.append("file", this.uploadForm.file);
        fd.append("allow_ai_ocr", this.uploadForm.allow_ai_ocr ? "true" : "false");
        for (const k of ["title", "document_type_code", "scope_type", "sector_code", "certificate_number", "issue_date", "expiry_date", "issuing_authority", "activity_covered", "amount_mad", "dossier_folder_id", "replace_document_id"]) {
          if (this.uploadForm[k] !== "" && this.uploadForm[k] != null) fd.append(k, this.uploadForm[k]);
        }
        if (this.uploadForm.destination === "dossier" || this.uploadForm.is_tender_specific) {
          fd.append("is_tender_specific", "true");
        }
        if (this.uploadForm.is_signed_final) fd.append("is_signed_final", "true");
        if (this.selectedFolderId && !this.uploadForm.replace_document_id && !this.uploadForm.dossier_folder_id && this.uploadForm.destination === "permanent" && !this.isFolderDossier(this.selectedFolderId)) {
          fd.append("folder_id", this.selectedFolderId);
        }
        const data = await this._fetchJson("/api/documents/upload", { method: "POST", body: fd });
        this.uploadModalOpen = false;
        const syncedN = Number(data.synced_active_dossiers_count || 0);
        const syncNote = syncedN > 0 ? ` · lié automatiquement à ${syncedN} dossier(s) AO/BDC actif(s)` : "";
        this.notify((data.duplicate_detected ? "Enregistré (doublon SHA-256 détecté)" : "Document enregistré") + syncNote + ".");
        await this.refreshAll();
        if (data.document) await this.openDocDetail(data.document);
      } catch (e) {
        this.notify(e.message, "error");
      } finally {
        this.uploading = false;
      }
    },

    async promoteDocToReusable(doc) {
      if (!doc || !doc.id) return;
      try {
        await this._fetchJson(`/api/documents/items/${doc.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ is_tender_specific: false }),
        });
        this.selectedDoc = null;
        this.notify("Document promu en pièce / référence réutilisable dans le coffre permanent.");
        await this.refreshAll();
      } catch (e) {
        this.notify(e.message, "error");
      }
    },

    dossierOutcomeLabel(oc) {
      return ({
        in_progress: "En cours",
        submitted: "Déposé",
        won: "Gagné / Attribué",
        lost: "Non retenu",
        cancelled: "Annulé",
        archived: "Archivé",
      })[oc] || oc || "Archivé";
    },
    dossierOutcomeBadgeClass(oc) {
      if (oc === "won") return "hub-badge hub-badge--ok";
      if (oc === "lost" || oc === "cancelled") return "hub-badge hub-badge--danger";
      if (oc === "in_progress" || oc === "submitted") return "hub-badge hub-badge--info";
      return "hub-badge hub-badge--warn";
    },
    docDisplayStatusLabel(d) {
      if (d?.is_tender_specific) {
        return d?.metadata_json?.is_signed_final ? "Archivé · Signé" : "Pièce AO/BDC";
      }
      return this.statusLabel(d?.computed?.status);
    },
    docDisplayStatusBadgeClass(d) {
      if (d?.is_tender_specific) {
        return d?.metadata_json?.is_signed_final ? "hub-badge hub-badge--ok" : "hub-badge hub-badge--info";
      }
      return this.statusBadgeClass(d?.computed?.status);
    },
    formatMad(val) {
      if (val == null || val === "" || Number.isNaN(Number(val))) return "";
      const num = Number(val);
      if (num >= 1e6) return `${(num / 1e6).toFixed(2).replace(".", ",")} M DH`;
      if (num >= 1e3) return `${Math.round(num / 1e3)} k DH`;
      return `${Math.round(num)} DH`;
    },
    openDossierModal(d = null) {
      if (d) {
        this.dossierModal = {
          open: true,
          id: d.id,
          kind: d.kind || "ao",
          is_historical: d.is_historical !== false,
          reference: d.reference || "",
          buyer_name: d.buyer_name || "",
          display_name: d.display_name || "",
          year: d.year || new Date().getFullYear(),
          outcome: d.outcome || "won",
          submission_date: d.submission_date || "",
          award_amount_mad: d.award_amount_mad ?? "",
          envelope_mode: d.envelope_mode || "3_env",
          sector_code: d.sector_code || "",
          notes: d.notes || "",
        };
      } else {
        this.dossierModal = {
          open: true,
          id: null,
          kind: "ao",
          is_historical: true,
          reference: "",
          buyer_name: "",
          display_name: "",
          year: new Date().getFullYear(),
          outcome: "won",
          submission_date: "",
          award_amount_mad: "",
          envelope_mode: "3_env",
          sector_code: "",
          notes: "",
        };
      }
    },
    async saveDossierModal() {
      const m = this.dossierModal;
      const body = {
        kind: m.kind,
        is_historical: Boolean(m.is_historical),
        reference: (m.reference || "").trim(),
        buyer_name: (m.buyer_name || "").trim(),
        display_name: (m.display_name || "").trim(),
        year: m.year ? Number(m.year) : null,
        outcome: m.outcome || "won",
        submission_date: m.submission_date || null,
        award_amount_mad: m.award_amount_mad !== "" && m.award_amount_mad != null ? Number(m.award_amount_mad) : null,
        envelope_mode: m.envelope_mode || "3_env",
        sector_code: m.sector_code || null,
        notes: (m.notes || "").trim(),
      };
      try {
        let createdDossierId = "";
        if (m.id) {
          await this._fetchJson(`/api/documents/dossiers/${m.id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          this.notify("Dossier mis à jour.");
        } else {
          const created = await this._fetchJson("/api/documents/dossiers", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          createdDossierId = created?.dossier?.id || "";
          this.notify("Dossier AO / BDC créé.");
        }
        this.dossierModal.open = false;
        await Promise.all([this.loadFolders(), this.loadDossiers()]);
        if (this.returnToUploadAfterDossier && createdDossierId) {
          this.returnToUploadAfterDossier = false;
          this.uploadForm.destination = "dossier";
          this.uploadForm.is_tender_specific = true;
          this.uploadForm.dossier_folder_id = createdDossierId;
          this.uploadModalOpen = true;
        }
      } catch (e) {
        this.notify(e.message, "error");
      }
    },
    async downloadDossierZip(folderId, fallbackName = "dossier") {
      if (!folderId) return;
      try {
        const res = await fetch(`/api/documents/folders/${folderId}/pack-zip`, { credentials: "same-origin" });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(data.detail || `Impossible d'exporter le ZIP (HTTP ${res.status}).`);
        }
        const blob = await res.blob();
        const disp = res.headers.get("Content-Disposition") || "";
        const m = disp.match(/filename="?([^"]+)"?/i);
        const filename = m ? m[1] : `${String(fallbackName).replace(/[^a-zA-Z0-9._-]+/g, "_")}.zip`;
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1500);
        this.notify("Archive ZIP générée et téléchargée.");
      } catch (e) {
        this.notify(e.message || "Aucun document exportable dans ce dossier.", "error");
      }
    },
    async openDossierInVault(dossierId, envelopeId = null) {
      await this.openDossierWorkspace(dossierId, envelopeId);
    },

    async openDocDetail(doc) {
      this.selectedDoc = doc;
      this.showPreview = false;
      this.docVersions = [];
      this.editDocForm = {
        issue_date: doc.issue_date || "",
        expiry_date: doc.expiry_date || "",
        next_review_date: doc.next_review_date || "",
        estimated_lead_time_days: doc.estimated_lead_time_days ?? "",
        activity_covered: doc.activity_covered || "",
        person_id: doc.person_id || "",
        asset_id: doc.asset_id || "",
      };
      try {
        this.docVersions = (await this._fetchJson(`/api/documents/items/${doc.id}/versions`)).versions || [];
      } catch { this.docVersions = []; }
    },
    openDocById(docId) {
      const found = this.documents.find((d) => d.id === docId);
      if (found) this.openDocDetail(found);
      else this.navigateTab("vault");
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
          person_id: this.editDocForm.person_id || "",
          asset_id: this.editDocForm.asset_id || "",
        };
        if (confirmVerify) body.verification_status = "confirmed";
        await this._fetchJson(`/api/documents/items/${this.selectedDoc.id}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        });
        this.selectedDoc = null;
        this.notify(confirmVerify ? "Document confirmé et vérifié." : "Métadonnées mises à jour.");
        await this.refreshAll();
      } catch (e) { this.notify(e.message, "error"); }
    },
    async archiveDoc(docId) {
      try {
        await this._fetchJson(`/api/documents/items/${docId}`, { method: "DELETE" });
        this.selectedDoc = null;
        this.notify("Document archivé (historique conservé).");
        await this.refreshAll();
      } catch (e) { this.notify(e.message, "error"); }
    },

    openFolderModal(folder) {
      this.folderModal = { open: true, folderId: folder?.id || null, name: folder?.display_name || "" };
    },
    async saveFolderModal() {
      const name = (this.folderModal.name || "").trim();
      if (!name) return;
      try {
        if (this.folderModal.folderId) {
          await this._fetchJson(`/api/documents/folders/${this.folderModal.folderId}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ display_name: name }) });
        } else {
          await this._fetchJson("/api/documents/folders", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ display_name: name, parent_id: this.selectedFolderId || null }) });
        }
        this.folderModal.open = false;
        await this.loadFolders();
        this.notify("Dossier enregistré.");
      } catch (e) { this.notify(e.message, "error"); }
    },
    async deleteFolder(folder) {
      if (!folder || !folder.id) return;
      const docCount = Number(folder.document_count || 0);
      const msg = docCount > 0
        ? `Retirer le dossier « ${folder.display_name} » ? Les ${docCount} document(s) resteront disponibles dans « Tous les documents ».`
        : `Supprimer le dossier « ${folder.display_name} » ?`;
      if (typeof window !== "undefined" && !window.confirm(msg)) return;
      try {
        const res = await this._fetchJson(`/api/documents/folders/${folder.id}`, { method: "DELETE" });
        this.folderModal.open = false;
        if (this.selectedFolderId === folder.id) {
          this.selectedFolderId = null;
          this.syncUrl({ replace: true });
          await this.loadDocuments();
        }
        await this.loadFolders();
        this.notify(res.mode === "deleted" ? "Dossier supprimé." : "Dossier retiré (documents conservés).");
      } catch (e) { this.notify(e.message, "error"); }
    },
    deleteCurrentModalFolder() {
      const fid = this.folderModal.folderId;
      if (!fid) return;
      const found = this.folders.find((f) => f.id === fid) || { id: fid, display_name: this.folderModal.name, document_count: 0 };
      return this.deleteFolder(found);
    },

    openScopeModal(sc) {
      this.scopeModal = { open: true, key: sc.key, label: sc.label, name: "", kind: sc.kinds[0]?.v || "", identifier: "", kinds: sc.kinds };
    },
    async saveScopeModal() {
      if (!this.scopeModal.name.trim()) return;
      try {
        await this._fetchJson(`/api/documents/scope/${this.scopeModal.key}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: this.scopeModal.name.trim(), kind: this.scopeModal.kind, identifier: this.scopeModal.identifier.trim() }),
        });
        this.scopeModal.open = false;
        await this.loadEntities();
        this.notify("Élément ajouté au périmètre.");
      } catch (e) { this.notify(e.message, "error"); }
    },

    _isClosedRequestStatus(st) {
      return ["cancelled", "rejected", "issued"].includes(st);
    },
    filteredRequests() {
      const list = this.requests || [];
      if (this.requestViewFilter === "all") return list;
      if (this.requestViewFilter === "closed") return list.filter((r) => this._isClosedRequestStatus(r.status));
      return list.filter((r) => !this._isClosedRequestStatus(r.status));
    },
    requestCountByFilter(mode) {
      const list = this.requests || [];
      if (mode === "all") return list.length;
      if (mode === "closed") return list.filter((r) => this._isClosedRequestStatus(r.status)).length;
      return list.filter((r) => !this._isClosedRequestStatus(r.status)).length;
    },
    requestStatusBadgeClass(st) {
      if (st === "issued") return "hub-badge hub-badge--ok";
      if (st === "rejected") return "hub-badge hub-badge--danger";
      if (st === "cancelled") return "border border-slate-700 bg-slate-800/70 text-slate-400";
      if (st === "awaiting_info") return "hub-badge hub-badge--warn";
      return "hub-badge hub-badge--info";
    },
    async startRequest(docTypeCode, documentId = null) {
      if (this.startingRequest) return;
      this.startingRequest = true;
      try {
        const res = await this._fetchJson("/api/documents/requests", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ document_type_code: docTypeCode, document_id: documentId }),
        });
        this.requestViewFilter = "active";
        await this.navigateTab("requests");
        await this.refreshAll();
        const r = res?.request;
        if (res?.reused) {
          this.notify("Une démarche active existe déjà — fiche existante ouverte.");
        } else {
          this.notify(
            r?.supports_docx && !r?.docx_is_optional
              ? "Préparation lancée — modèle brouillon prêt à télécharger."
              : "Guide de démarche créé — suivez les étapes et le portail officiel."
          );
        }
      } catch (e) { this.notify(e.message, "error"); }
      finally { this.startingRequest = false; }
    },
    async deleteRequest(req) {
      if (!req || !req.id) return;
      const msg = `Supprimer définitivement la démarche « ${req.title} » ?`;
      if (typeof window !== "undefined" && !window.confirm(msg)) return;
      try {
        await this._fetchJson(`/api/documents/requests/${req.id}`, { method: "DELETE" });
        await this.refreshAll();
        this.notify("Demande supprimée.");
      } catch (e) { this.notify(e.message, "error"); }
    },
    requestStatusLabel(st) {
      return ({
        to_prepare: "À préparer",
        ready_for_submission: "Prête à déposer",
        submitted: "Déposée",
        awaiting_info: "Complément demandé",
        under_review: "En cours d'étude",
        issued: "Délivrée",
        rejected: "Rejetée",
        cancelled: "Annulée",
      })[st] || st;
    },
    async transitionRequest(req, newStatus) {
      try {
        await this._fetchJson(`/api/documents/requests/${req.id}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ status: newStatus }),
        });
        await this.refreshAll();
        if (newStatus === "issued") {
          this.openUploadModal(req.document_type_code, req.document_id || "");
          this.notify("Demande délivrée — téléversez la pièce reçue pour fermer la boucle.");
        } else {
          this.notify("Statut mis à jour.");
        }
      } catch (e) { this.notify(e.message, "error"); }
    },

    openEditEntity(ent) { this.editEntity = { ...ent, sectors: [...(ent.sectors || [])] }; },
    openNewEntityModal() {
      this.editEntity = { id: null, entity_role: "consortium_member", legal_name: "", legal_form: "sarl", bidder_type: "standard", sectors: [], is_primary: false };
    },
    async saveEntity() {
      if (!this.editEntity?.legal_name?.trim()) return;
      try {
        if (this.editEntity.id) {
          const res = await this._fetchJson(`/api/documents/entities/${this.editEntity.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(this.editEntity) });
          this.notify(`Entité mise à jour (${res.flagged_documents || 0} document(s) signalé(s)).`);
        } else {
          await this._fetchJson("/api/documents/entities", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(this.editEntity) });
          this.notify("Entité ajoutée.");
        }
        this.editEntity = null;
        await this.refreshAll();
      } catch (e) { this.notify(e.message, "error"); }
    },

    sectorLabel(code) { return (this.catalog.sectors || []).find((s) => s.code === code)?.label || code; },
    docTypeLabel(code) { return (this.catalog.doc_types || []).find((d) => d.code === code)?.label || code; },
    procedureLabel(proc) {
      return ({ ao: "AO", bdc: "BDC", both: "AO & BDC" })[proc] || "";
    },
    procedureBadgeClass(proc) {
      if (proc === "ao") return "hub-badge hub-badge--review";
      if (proc === "bdc") return "hub-badge hub-badge--info";
      return "border border-slate-700 bg-slate-800/70 text-slate-300";
    },
    scopeLabel(scope) {
      return ({
        company: "Société",
        person: "Par signataire / personne",
        site: "Par site",
        product: "Par produit",
        vehicle: "Par véhicule",
        activity: "Par activité",
        lot: "Par lot",
      })[scope] || "";
    },
    stageLabel(st) {
      return ({ expired_docs: "Expirés à renouveler", bid_submission: "Dépôt de l'offre", provisional_award: "Attribution (Art. 43 / BDC)", pre_mobilisation: "Avant démarrage", execution: "Exécution", renewal: "Renouvellement" })[st] || st;
    },
    _criticalPhaseDefs() {
      return [
        {
          key: "expired_docs",
          title: "Expirés dans le coffre",
          subtitle: "Pièces déjà déposées dont la validité ou l'âge légal est dépassé — à remplacer immédiatement.",
          badge: "Urgent",
          badgeClass: "hub-badge hub-badge--danger",
          dotColor: "#f43f5e",
        },
        {
          key: "bid_submission",
          title: "Dépôt de l'offre",
          subtitle: "Pièces exigées dès la soumission — leur absence peut empêcher le dépôt ou provoquer un rejet.",
          badge: "Bloquant au dépôt",
          badgeClass: "hub-badge hub-badge--danger",
          dotColor: "#f43f5e",
        },
        {
          key: "provisional_award",
          title: "Attribution provisoire (Art. 43 / BDC)",
          subtitle: "Non demandées dans le pli initial, mais à fournir sous délai court (7 j en AO) une fois retenu.",
          badge: "Délai court",
          badgeClass: "hub-badge hub-badge--warn",
          dotColor: "#f59e0b",
        },
        {
          key: "pre_mobilisation",
          title: "Avant démarrage",
          subtitle: "Pièces requises avant ordre de service ou mobilisation sur site.",
          badge: "Pré-démarrage",
          badgeClass: "hub-badge hub-badge--info",
          dotColor: "#06b6d4",
        },
        {
          key: "execution",
          title: "Pendant l'exécution",
          subtitle: "Contrôles périodiques à maintenir valides tout au long du marché.",
          badge: "Exécution",
          badgeClass: "hub-badge hub-badge--review",
          dotColor: "#6366f1",
        },
      ];
    },
    _itemPhaseKey(item) {
      if (item?.phase_key) return item.phase_key;
      if (item?.kind === "document" && ["expired", "max_age_exceeded", "expiring_before_required_stage"].includes(item.status)) {
        return "expired_docs";
      }
      return item?.required_stage || "bid_submission";
    },
    filteredCriticalItems() {
      const items = this.readiness.queues?.critical || [];
      if (this.criticalProcFilter === "all") return items;
      return items.filter((it) => {
        const pt = it.procedure_type || "both";
        return pt === "both" || pt === this.criticalProcFilter;
      });
    },
    criticalCountForProc(proc) {
      const items = this.readiness.queues?.critical || [];
      if (proc === "all") return items.length;
      return items.filter((it) => {
        const pt = it.procedure_type || "both";
        return pt === "both" || pt === proc;
      }).length;
    },
    criticalPhases() {
      const items = this.filteredCriticalItems();
      const grouped = {};
      for (const it of items) {
        const k = this._itemPhaseKey(it);
        if (!grouped[k]) grouped[k] = [];
        grouped[k].push(it);
      }
      const defs = this._criticalPhaseDefs();
      const known = new Set(defs.map((d) => d.key));
      const out = defs
        .filter((d) => (grouped[d.key] || []).length > 0)
        .map((d) => ({ ...d, items: grouped[d.key] }));
      for (const [k, list] of Object.entries(grouped)) {
        if (!known.has(k) && list.length > 0) {
          out.push({
            key: k,
            title: this.stageLabel(k),
            subtitle: "",
            badge: "À préparer",
            badgeClass: "hub-badge hub-badge--warn",
            dotColor: "#94a3b8",
            items: list,
          });
        }
      }
      return out;
    },
    criticalPhaseSummary() {
      const phases = this.criticalPhases();
      if (!phases.length) return "";
      const short = {
        expired_docs: "expiré(s)",
        bid_submission: "au dépôt",
        provisional_award: "à l'attribution",
        pre_mobilisation: "avant démarrage",
        execution: "en exécution",
      };
      return phases.map((p) => `${p.items.length} ${short[p.key] || p.title.toLowerCase()}`).join(" · ");
    },
    toggleCriticalPhase(key) {
      this.criticalCollapsed = { ...this.criticalCollapsed, [key]: !this.criticalCollapsed[key] };
    },
    auditActionLabel(action) {
      return ({
        entity_updated: "Entité modifiée",
        acquisition_request_created: "Démarche créée",
        acquisition_request_status: "Statut démarche",
        document_uploaded: "Pièce déposée",
        document_version_uploaded: "Nouvelle version",
        document_updated: "Pièce modifiée",
        document_archived: "Pièce archivée",
        folder_created: "Dossier créé",
        folder_updated: "Dossier modifié",
        folder_archived: "Dossier archivé",
        folder_deleted: "Dossier supprimé",
      })[action] || action;
    },
    auditTargetLabel(target) {
      return ({
        company_entity: "Entité",
        doc_acquisition_request: "Démarche",
        company_document: "Document",
        doc_folder: "Dossier",
      })[target] || target;
    },
    _fmtAuditVal(v) {
      if (v == null || v === "") return "vide";
      if (Array.isArray(v)) return v.length ? v.join(", ") : "aucun";
      return String(v);
    },
    formatAuditDiff(lg) {
      const before = lg?.before_json || {};
      const after = lg?.after_json || {};
      const hasBefore = lg?.before_json && Object.keys(before).length > 0;
      const lines = [];
      if (hasBefore) {
        const skip = new Set(["changed_fields", "flagged_docs"]);
        for (const k of Object.keys(before)) {
          if (skip.has(k)) continue;
          const bVal = this._fmtAuditVal(before[k]);
          const aVal = k in after ? this._fmtAuditVal(after[k]) : "—";
          lines.push(`${k} : ${bVal} → ${aVal}`);
        }
        if (typeof after.flagged_docs === "number" && after.flagged_docs > 0) {
          lines.push(`${after.flagged_docs} pièce(s) à revoir`);
        }
        return lines.join(" · ");
      }
      if (after.document_type_code) {
        const label = this.docTypeLabel(after.document_type_code);
        const st = after.status ? ` · ${this.requestStatusLabel(after.status)}` : "";
        const mode = after.action_mode || after.workflow_path || "";
        return `${label}${mode ? " · " + mode : ""}${st}`;
      }
      if (Array.isArray(after.changed_fields)) {
        const f = after.changed_fields.join(", ");
        const fl = typeof after.flagged_docs === "number" ? ` (${after.flagged_docs} à revoir)` : "";
        return `Champs : ${f}${fl} · (avant non enregistré)`;
      }
      return JSON.stringify(after);
    },
    statusLabel(st) {
      return ({ compliant: "Conforme", expired: "Expiré", max_age_exceeded: "Âge dépassé", expiring_before_required_stage: "Expire avant échéance", awaiting_verification: "À vérifier", missing_from_hub: "Absent du coffre", pending_issuance_or_renewal: "En cours" })[st] || st || "À vérifier";
    },
    statusBadgeClass(st) {
      if (st === "compliant") return "hub-badge hub-badge--ok";
      if (st === "conflicting_requirements") return "hub-badge hub-badge--conflict";
      if (["expired", "max_age_exceeded", "expiring_before_required_stage", "missing_from_hub"].includes(st)) return "hub-badge hub-badge--danger";
      if (st === "pending_issuance_or_renewal") return "hub-badge hub-badge--info";
      return "hub-badge hub-badge--warn";
    },
  };
};
