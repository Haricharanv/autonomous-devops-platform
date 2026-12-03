#!/usr/bin/env bash
# ==============================================================================
# Intelligent Autonomous DevOps Deployment Platform - End-to-End Demo Script
# Description: Demonstrates end-to-end containerized deployment, Minikube image
#              loading, Ansible orchestration, Kubernetes pod readiness, dynamic
#              load testing, HPA autoscaling, bad deployment rollback, and the
#              autonomous AI Decision Engine with decision logs.
# ==============================================================================

set -eo pipefail

# ------------------------------------------------------------------------------
# Color Constants & UI Styling
# ------------------------------------------------------------------------------
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
PURPLE='\033[0;35m'
CYAN='\033[0;36m'
WHITE='\033[1;37m'
BOLD='\033[1m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ -x "${PROJECT_ROOT}/.venv/bin/python3" ]]; then
    PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python3"
else
    PYTHON_BIN="python3"
fi

PF_PID=""
cleanup_port_forward() {
    if [[ -n "${PF_PID}" ]]; then
        kill "${PF_PID}" 2>/dev/null || true
    fi
}
trap cleanup_port_forward EXIT

# ------------------------------------------------------------------------------
# Logging & Helper Functions
# ------------------------------------------------------------------------------
log_title() {
    echo -e "\n${BOLD}${PURPLE}==============================================================================${NC}"
    echo -e "${BOLD}${CYAN}  $1${NC}"
    echo -e "${BOLD}${PURPLE}==============================================================================${NC}\n"
}

log_step() {
    echo -e "${BOLD}${BLUE}==>${NC} ${BOLD}${WHITE}$1${NC}"
}

log_info() {
    echo -e "  ${BLUE}ℹ [INFO]${NC} $1"
}

log_success() {
    echo -e "  ${GREEN}✓ [SUCCESS]${NC} $1"
}

log_warn() {
    echo -e "  ${YELLOW}⚠ [WARN]${NC} $1"
}

log_error() {
    echo -e "  ${RED}✗ [ERROR]${NC} $1"
}

pause_or_continue() {
    local message="${1:-Press [ENTER] to proceed to next stage...}"
    if [[ "${NON_INTERACTIVE}" != "true" ]]; then
        echo -e "\n${BOLD}${YELLOW}>>> ${message}${NC}"
        read -r
    else
        sleep 1
    fi
}

# ------------------------------------------------------------------------------
# CLI Flags & Arguments
# ------------------------------------------------------------------------------
NON_INTERACTIVE=false
LOAD_DURATION=20
LOAD_CONCURRENCY=8
SKIP_CLEANUP=false

show_help() {
    cat << EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  -y, --non-interactive       Execute all demonstration stages without pausing
  --load-duration SEC         Duration for the concurrency load test (default: 20s)
  --load-concurrency NUM      Number of concurrent worker threads (default: 8)
  --skip-cleanup              Do not prompt for cleanup at the end of the demo
  -h, --help                  Display this help message and exit

Description:
  Automates the complete platform verification:
  1. Docker image build & Minikube import
  2. Ansible / Kubernetes deployment
  3. Real-time pod readiness verification
  4. Dynamic load testing & HPA autoscaling
  5. Fault injection & automated rollback
  6. AI Decision Engine closed-loop evaluation
  7. Optional automated teardown
EOF
    exit 0
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -y|--non-interactive)
            NON_INTERACTIVE=true
            shift
            ;;
        --load-duration)
            LOAD_DURATION="$2"
            shift 2
            ;;
        --load-concurrency)
            LOAD_CONCURRENCY="$2"
            shift 2
            ;;
        --skip-cleanup)
            SKIP_CLEANUP=true
            shift
            ;;
        -h|--help)
            show_help
            ;;
        *)
            log_error "Unknown option: $1"
            echo "Use --help for usage details."
            exit 1
            ;;
    esac
done

# ------------------------------------------------------------------------------
# Banner
# ------------------------------------------------------------------------------
echo -e "${BOLD}${CYAN}"
cat << "EOF"
  ___            ___            ___      _       _           _   
 |   \ _____ __ / _ \ _ __  ___| _ \__ _| |_ ___| |_  ___ __| |  
 | |) / -_) V // (_) | '_ \(_-<  _/ _` |  _/ _| ' \/ -_) _` |  
 |___/\___|\_/  \___/| .__/__/_/_| \__,_|\__\__|_||_\___|__,_|  
                     |_|                                         
  Intelligent Autonomous DevOps Platform End-to-End Showcase
EOF
echo -e "${NC}"

# ------------------------------------------------------------------------------
# Stage 1: Pre-flight Verification
# ------------------------------------------------------------------------------
log_title "STAGE 1: Pre-Flight Environment Checks"

for required_path in \
    "${PROJECT_ROOT}/app/app.py" \
    "${PROJECT_ROOT}/docker/Dockerfile" \
    "${PROJECT_ROOT}/kubernetes/deployment.yaml" \
    "${PROJECT_ROOT}/ansible/playbooks/deploy.yml" \
    "${PROJECT_ROOT}/ai-engine/main.py"; do
    if [[ ! -f "${required_path}" ]]; then
        log_error "Missing expected project file: ${required_path}"
        exit 1
    fi
done

log_step "Validating Minikube cluster status..."
if ! command -v minikube >/dev/null 2>&1; then
    log_error "Minikube is not installed. Run 'bash scripts/setup.sh' first."
    exit 1
fi

MK_STATUS=$(minikube status --format='{{.Host}}' 2>/dev/null || echo "Stopped")
if [[ "${MK_STATUS}" != *"Running"* ]]; then
    log_warn "Minikube cluster is not running. Starting Minikube now..."
    minikube start --driver=docker --cpus=2 --memory=4096
fi
log_success "Minikube cluster is active."

log_step "Ensuring 'devops-platform' namespace exists..."
kubectl apply -f "${PROJECT_ROOT}/kubernetes/namespace.yaml" >/dev/null 2>&1
log_success "Namespace 'devops-platform' confirmed."

pause_or_continue "Press [ENTER] to build Docker image and load into Minikube..."

# ------------------------------------------------------------------------------
# Stage 2: Build Docker Image Locally
# ------------------------------------------------------------------------------
log_title "STAGE 2: Building Docker Container Image"

IMAGE_NAME="devops-demo-app:latest"
log_step "Building Docker image: ${IMAGE_NAME}..."
docker build -t "${IMAGE_NAME}" -f "${PROJECT_ROOT}/docker/Dockerfile" "${PROJECT_ROOT}/app"
log_success "Docker image '${IMAGE_NAME}' built successfully."

# ------------------------------------------------------------------------------
# Stage 3: Load Image into Minikube
# ------------------------------------------------------------------------------
log_title "STAGE 3: Loading Image into Minikube Cluster"

log_step "Transferring image '${IMAGE_NAME}' to Minikube environment..."
minikube image load "${IMAGE_NAME}"
log_success "Image '${IMAGE_NAME}' loaded into Minikube."

pause_or_continue "Press [ENTER] to deploy the application with Ansible..."

# ------------------------------------------------------------------------------
# Stage 4: Deploy Application Using Ansible (with K8s Manifest Fallback)
# ------------------------------------------------------------------------------
log_title "STAGE 4: Deploying Application via Ansible & Kubernetes"

if command -v ansible-playbook >/dev/null 2>&1; then
    log_step "Executing Ansible deployment playbook..."
    ansible-playbook -i "${PROJECT_ROOT}/ansible/inventory/hosts.yml" \
        "${PROJECT_ROOT}/ansible/playbooks/deploy.yml"
    log_success "Ansible deployment execution finished."
else
    log_warn "Ansible not found. Falling back to direct kubectl deployment..."
    kubectl apply -f "${PROJECT_ROOT}/kubernetes/configmap.yaml"
    kubectl apply -f "${PROJECT_ROOT}/kubernetes/deployment.yaml"
    kubectl apply -f "${PROJECT_ROOT}/kubernetes/service.yaml"
    kubectl apply -f "${PROJECT_ROOT}/kubernetes/hpa.yaml"
    log_success "Kubernetes manifests applied."
fi

# ------------------------------------------------------------------------------
# Stage 5: Wait for Pods Readiness
# ------------------------------------------------------------------------------
log_title "STAGE 5: Verifying Kubernetes Pod Readiness"

log_step "Waiting for pods in 'devops-platform' with label app=devops-demo-app..."
kubectl wait --namespace devops-platform \
    --for=condition=ready pod \
    --selector=app=devops-demo-app \
    --timeout=120s

log_success "All application pods are Ready!"
echo -e "\n${BOLD}${CYAN}Active Deployment Pods:${NC}"
kubectl get pods -n devops-platform -l app=devops-demo-app -o wide

pause_or_continue "Press [ENTER] to run concurrent load test and observe autoscaling..."

# ------------------------------------------------------------------------------
# Stage 6: Expose App & Run Dynamic Load Test (Trigger Auto-scaling)
# ------------------------------------------------------------------------------
log_title "STAGE 6: Dynamic Load Testing & Real-Time HPA Auto-Scaling"

pkill -f "kubectl port-forward.*devops-demo-app" 2>/dev/null || true
kubectl port-forward svc/devops-demo-app -n devops-platform 5000:80 >/dev/null 2>&1 &
PF_PID=$!
sleep 2

TARGET_URL="http://127.0.0.1:5000/load"
log_info "Target Endpoint: ${TARGET_URL}"

if curl -sf http://127.0.0.1:5000/health | grep -q "healthy"; then
    log_success "Endpoint responded with 200 OK."
else
    log_warn "Endpoint check inconclusive; proceeding with test."
fi

log_step "Executing concurrent load testing script against POST /load..."
"${PYTHON_BIN}" "${SCRIPT_DIR}/load_test.py" \
    --url "${TARGET_URL}" \
    --method POST \
    --duration "${LOAD_DURATION}" \
    --concurrency "${LOAD_CONCURRENCY}" \
    --intensity-min 50 \
    --intensity-max 400 \
    --req-duration 0.05

log_step "Observing Horizontal Pod Autoscaler (HPA) and replica count updates..."
for i in {1..3}; do
    echo -e "\n${BOLD}${WHITE}[Snapshot ${i}/3] Horizontal Pod Autoscaler & Pod Status:${NC}"
    kubectl get hpa -n devops-platform || true
    kubectl get pods -n devops-platform -l app=devops-demo-app --no-headers | awk '{print "  Pod: " $1 " | Status: " $3 " | Restarts: " $4}'
    sleep 4
done

pause_or_continue "Press [ENTER] to inject a faulty deployment and trigger rollback..."

# ------------------------------------------------------------------------------
# Stage 7: Trigger Bad Deployment & Demonstrate Automated Rollback
# ------------------------------------------------------------------------------
log_title "STAGE 7: Fault Injection & Automated Self-Healing Rollback"

log_step "Deploying invalid container image: 'devops-demo-app:v999.invalid'..."
kubectl set image deployment/devops-demo-app devops-demo-app=devops-demo-app:v999.invalid -n devops-platform

log_info "Observing Kubernetes pod failure events (ImagePullBackOff / ErrImagePull)..."
sleep 4
kubectl get pods -n devops-platform -l app=devops-demo-app --no-headers | awk '{print "  Pod: " $1 " | Status: " $3}'

log_warn "Deployment failure detected. Initiating self-healing rollback..."

if command -v ansible-playbook >/dev/null 2>&1; then
    ansible-playbook -i "${PROJECT_ROOT}/ansible/inventory/hosts.yml" \
        "${PROJECT_ROOT}/ansible/playbooks/rollback.yml"
else
    kubectl rollout undo deployment/devops-demo-app -n devops-platform
fi

log_step "Verifying rollout restoration status..."
kubectl rollout status deployment/devops-demo-app -n devops-platform --timeout=90s
log_success "Deployment successfully rolled back to stable revision!"

echo -e "\n${BOLD}${GREEN}Restored Healthy Pods:${NC}"
kubectl get pods -n devops-platform -l app=devops-demo-app -o wide

pause_or_continue "Press [ENTER] to run the AI Decision Engine evaluation cycle..."

# ------------------------------------------------------------------------------
# Stage 8: Run AI Decision Engine
# ------------------------------------------------------------------------------
log_title "STAGE 8: AI Decision Engine Closed-Loop Telemetry & Control"

log_step "Executing AI Decision Engine single cycle (dry-run mode)..."
"${PYTHON_BIN}" "${PROJECT_ROOT}/ai-engine/main.py" \
    --config "${PROJECT_ROOT}/ai-engine/config.yaml" \
    --once \
    --dry-run

# Clean up port-forward process
cleanup_port_forward
PF_PID=""

# ------------------------------------------------------------------------------
# Stage 9: Cleanup Option
# ------------------------------------------------------------------------------
log_title "STAGE 9: Demonstration Completed - Resource Cleanup"

echo -e "${BOLD}${GREEN}✔ All demonstration stages executed successfully!${NC}\n"

if [[ "${SKIP_CLEANUP}" == "true" ]]; then
    log_info "Skipping cleanup (--skip-cleanup specified)."
elif [[ "${NON_INTERACTIVE}" != "true" ]]; then
    read -r -p "Would you like to execute 'scripts/cleanup.sh' to purge test resources now? [y/N]: " RUN_CLEANUP
    if [[ "${RUN_CLEANUP}" =~ ^[Yy]$ ]]; then
        bash "${SCRIPT_DIR}/cleanup.sh"
    else
        log_info "Resources retained in namespace 'devops-platform'."
        log_info "To clean up later, execute: 'bash scripts/cleanup.sh'"
    fi
else
    log_info "Non-interactive mode complete. Retaining resources."
fi
