# 09 — Authentication and Role-Based Access Control (RBAC)

Welcome to Chapter 9! In this chapter, we explore how ASTRA authenticates users, protects sensitive endpoints, and enforces Role-Based Access Control (RBAC).

A cardinal rule of secure engineering is: **Frontend visibility is for user convenience; real security is enforced strictly on the backend.** Never assume a user cannot click a button just because it's hidden in React!

---

## 1. The Four User Roles

ASTRA defines four distinct user roles in [`backend/app/models/domain.py`](file:///d:/Astra/backend/app/models/domain.py):

```python
class UserRole(str, Enum):
    ADMIN = "ADMIN"
    DEVELOPER = "DEVELOPER"
    TESTER = "TESTER"
    VIEWER = "VIEWER"
```

Here is what each role means in practical terms:

| Role | Who It Is For | What They Can Do | What They Are Blocked From Doing |
|---|---|---|---|
| **ADMIN** | System administrators and platform leads. | Full system access. Approve or reject newly registered users, manage platform settings, soft-delete users/projects, assign developers to projects. | None. Full platform governance. |
| **DEVELOPER** | Software engineers building and maintaining applications. | Create projects, trigger AST code analysis, generate tests, run test suites, inspect defects, trigger Automated Program Repair (APR), authorize GitHub PR creation for their assigned projects. | Cannot approve other users' accounts or access projects they are not assigned to. |
| **TESTER** | Quality assurance engineers and test specialists. | Generate test suites, execute tests, inspect failures, add defect comments. | Cannot trigger automated code repairs, modify source files in Code Studio, or authorize GitHub Pull Requests. |
| **VIEWER** | Stakeholders, managers, auditors, and clients. | Read-only access. View project metrics, inspect test run histories, view quality scorecards, export PDF reports. | **Blocked from all mutation actions.** Cannot create projects, generate tests, run executions, or trigger repairs (returns `HTTP 403 Forbidden`). |

---

## 2. Token Lifecycle & Session Security

ASTRA uses stateless **JSON Web Tokens (JWT)** combined with stateful database controls for maximum security:

```mermaid
sequenceDiagram
    autonumber
    actor User as User
    participant AuthAPI as POST /api/v1/auth/login
    participant DB as PostgreSQL
    participant Redis as Redis Blocklist

    User->>AuthAPI: Submits email & password
    AuthAPI->>DB: Fetch user by email
    AuthAPI->>AuthAPI: Verify bcrypt password hash
    AuthAPI->>AuthAPI: Check is_approved == True & is_active == True
    AuthAPI->>AuthAPI: Generate JWT (expires in 15 mins)
    AuthAPI-->>User: Returns access_token & sets HttpOnly cookie

    Note over User,AuthAPI: Subsequent API Request with Bearer Token

    User->>AuthAPI: GET /api/v1/projects (with Token)
    AuthAPI->>Redis: Check if token signature is in denylist
    Redis-->>AuthAPI: Not in denylist
    AuthAPI->>DB: Verify token_version matches user.token_version
    AuthAPI-->>User: Request authorized!
```

### Security Invariants Enforced
1. **Short-Lived Tokens (15-Minute TTL):** Access tokens expire after 15 minutes. If an attacker intercepts a token, it will become useless shortly afterward.
2. **Token Versioning (`token_version`):** When a user changes their password, `user.token_version` is incremented in PostgreSQL. Any older JWTs issued with the previous version are immediately rejected, logging out all active sessions across all devices.
3. **Logout Token Denylisting:** When a user logs out (`POST /api/v1/auth/logout`), the token's cryptographic signature is stored in Redis with a TTL equal to its remaining lifespan. Any future attempt to use that token is blocked with `HTTP 401 Unauthorized`.
4. **Registration Approval Gate:** Newly registered users receive `is_approved = False`. Even with a valid password, they cannot log in until an Administrator explicitly approves their account via `POST /api/v1/admin/users/{id}/approve`.

---

## 3. How Backend Permissions are Enforced

In FastAPI, permissions are enforced using **Dependency Injection** (`Depends`). You will see these decorators throughout the `backend/app/api/v1/` controllers:

```python
# Example from backend/app/api/v1/repair.py

@router.post("/defects/{defect_id}/trigger", response_model=RepairJobResponse)
async def trigger_defect_repair(
    defect_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)  # 1. Enforces valid login
):
    # 2. Enforces Role Check
    if current_user.role not in [UserRole.ADMIN, UserRole.DEVELOPER]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Administrators and Developers can trigger program repair."
        )

    # 3. Enforces Multi-Tenant Project Isolation
    defect = await _get_or_sync_defect(defect_id, db)
    await get_project_or_403(project_id=defect.project_id, current_user=current_user, db=db)
```

### The Three Layers of Defense on Every Request
1. **Layer 1: Identity (`get_current_user`):** Decodes the JWT header. If the token is missing, invalid, or expired, returns `HTTP 401 Unauthorized`.
2. **Layer 2: Role Permission:** Checks if `current_user.role` is in the allowed list for this action. If not, returns `HTTP 403 Forbidden`.
3. **Layer 3: Tenancy Isolation (`get_project_or_403`):** Even if a user is a `DEVELOPER`, they cannot touch a project unless they are an assigned member in `project_members` (or an `ADMIN`). If not assigned, returns `HTTP 403 Forbidden`.

---

## 4. How to Safely Add or Modify Permissions

Suppose you are adding a new endpoint that should only be accessible to Admins and Testers. Here is the exact pattern to follow:

```python
# In your router file (e.g. backend/app/api/v1/my_new_route.py)

from fastapi import APIRouter, Depends, HTTPException, status
from app.core.security import get_current_user
from app.models.domain import User, UserRole

router = APIRouter()

@router.post("/special-action")
async def special_action(current_user: User = Depends(get_current_user)):
    # Explicit role guard
    if current_user.role not in [UserRole.ADMIN, UserRole.TESTER]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access restricted to Administrators and Testers."
        )
    
    return {"status": "success"}
```

Always add a corresponding unit test in `backend/tests/security/` testing both positive access (Admin/Tester gets 200) and negative access (Developer/Viewer gets 403, unauthenticated gets 401).

---

**Next Up:** In [Chapter 10: Local Setup Guide](10-local-setup-guide.md), we guide you through cloning and running ASTRA on your local machine!
